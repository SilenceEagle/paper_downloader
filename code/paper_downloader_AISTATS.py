"""paper_downloader_AISTATS.py"""
import os
import sys
root_folder = os.path.abspath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(root_folder)
import lib.pmlr as pmlr
from lib.supplement_porcess import merge_main_supplement, move_main_and_supplement_2_one_directory, \
    move_main_and_supplement_2_one_directory_with_group
from lib.openreview import download_papers_given_url_and_group_id


def download_paper(
        year, save_dir, is_download_supplement=True, time_step_in_seconds=5, 
        source='pmlr', downloader='IDM'):
    """Download AISTATS papers and available supplemental material.

    Args:
        year (int): Conference year supported by the configured source.
        save_dir (str): Destination directory for downloaded files.
        is_download_supplement (bool): Download available supplemental material. Defaults to True.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 5.
        source (str): Paper source: 'pmlr' or 'openreview'. Defaults to 'pmlr'.
        downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to 'IDM'.

    Raises:
        ValueError: The requested year or source has no configured proceedings URL.
        AssertionError: source is neither 'pmlr' nor 'openreview'.
    """
    assert source in ['pmlr', 'openreview'], \
        f'only support source pmlr or openreview, but get {source}'
    # pmlr
    AISTATS_year_dict = {
        2025: 258,
        2024: 238,
        2023: 206,
        2022: 151,
        2021: 130,
        2020: 108,
        2019: 89,
        2018: 84,
        2017: 54,
        2016: 51,
        2015: 38,
        2014: 33,
        2013: 31,
        2012: 22,
        2011: 15,
        2010: 9,
        2009: 5,
        2007: 2
    }
    AISTATS_year_dict_R = {
        1995: 0,
        1997: 1,
        1999: 2,
        2001: 3,
        2003: 4,
        2005: 5

    }
    # openreview
    year_poster = [2026]
    year_oral = [2026]
    year_spotlight = [2026]

    if source == 'pmlr':
        if year in AISTATS_year_dict.keys():
            volume = f'v{AISTATS_year_dict[year]}'
        elif year in AISTATS_year_dict_R.keys():
            volume = f'r{AISTATS_year_dict_R[year]}'
        else:
            raise ValueError('''the given year's url is unknown (PMLR)!''')
        postfix = f'AISTATS_{year}'

        pmlr.download_paper_given_volume(
            volume=volume,
            save_dir=save_dir,
            postfix=postfix,
            is_download_supplement=is_download_supplement,
            time_step_in_seconds=time_step_in_seconds,
            downloader=downloader
        )
    else: # source == 'openreview'
        if year in year_oral:  # oral
            download_aistats_oral_papers(
                save_dir=save_dir,
                year=year,
                time_step_in_seconds=time_step_in_seconds,
                downloader=downloader
            )
        if year in year_spotlight:  # spotlight
            download_aistats_spotlight_papers(
                save_dir=save_dir,
                year=year,
                time_step_in_seconds=time_step_in_seconds,
                downloader=downloader
            )
        if year in year_poster:  # poster
            download_aistats_poster_papers(
                save_dir=save_dir,
                year=year,
                time_step_in_seconds=time_step_in_seconds,
                downloader=downloader
            )


def download_aistats_poster_papers(save_dir, year, base_url=None, start_page=1,
                                time_step_in_seconds=10, downloader='IDM',
                                proxy_ip_port=None):
    """Download AISTATS poster papers from OpenReview.

    Args:
        save_dir (str): Destination directory for downloaded files.
        year (int): Conference year supported by the configured source.
        base_url (str | None): Conference page URL; None selects the configured URL for the requested year. Defaults to
            None.
        start_page (int): First page to process in each selected OpenReview paper group. Defaults to 1.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 10.
        downloader (str | None): Download backend: 'IDM' or None for browser downloads. Defaults to 'IDM'.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.

    Raises:
        ValueError: No default URL is configured for the requested year and paper type.
    """
    group_id_dict = {
        2026: "tab-accept-poster",
    }
    if base_url is None:
        if year in group_id_dict:
            base_url = 'https://openreview.net/group?id=aistats.org/AISTATS/' \
                f'{year}/Conference#{group_id_dict[year]}'
        else:
            raise ValueError('the website url is not given for this year!')
    print(f'Downloading AISTATS-{year} poster papers...')
    no_pages_year = []
    save_dir = os.path.join(save_dir, 'poster') 
    download_papers_given_url_and_group_id(
        save_dir=save_dir,
        year=year,
        base_url=base_url,
        group_id=group_id_dict[year].replace('tab-', ''),
        conference='AISTATS',
        start_page=start_page,
        time_step_in_seconds=time_step_in_seconds,
        downloader=downloader,
        proxy_ip_port=proxy_ip_port,
        is_have_pages=(year not in no_pages_year),
        is_need_click_group_button=(year == 2018)
    )


def download_aistats_oral_papers(save_dir, year, base_url=None, start_page=1,
                                time_step_in_seconds=10, downloader='IDM',
                                proxy_ip_port=None):
    """Download AISTATS oral papers from OpenReview.

    Args:
        save_dir (str): Destination directory for downloaded files.
        year (int): Conference year supported by the configured source.
        base_url (str | None): Conference page URL; None selects the configured URL for the requested year. Defaults to
            None.
        start_page (int): First page to process in each selected OpenReview paper group. Defaults to 1.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 10.
        downloader (str | None): Download backend: 'IDM' or None for browser downloads. Defaults to 'IDM'.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.

    Raises:
        ValueError: No default URL is configured for the requested year and paper type.
    """
    group_id_dict = {
        2026: "tab-accept-oral",
    }
    if base_url is None:
        if year in group_id_dict:
            base_url = 'https://openreview.net/group?id=aistats.org/AISTATS/' \
                f'{year}/Conference#{group_id_dict[year]}'
        else:
            raise ValueError('the website url is not given for this year!')
    print(f'Downloading AISTATS-{year} oral papers...')
    no_pages_year = [2026]
    save_dir = os.path.join(save_dir, 'oral') 
    download_papers_given_url_and_group_id(
        save_dir=save_dir,
        year=year,
        base_url=base_url,
        group_id=group_id_dict[year].replace('tab-', ''),
        conference='AISTATS',
        start_page=start_page,
        time_step_in_seconds=time_step_in_seconds,
        downloader=downloader,
        proxy_ip_port=proxy_ip_port,
        is_have_pages=(year not in no_pages_year),
        is_need_click_group_button=(year == 2018)
    )


def download_aistats_spotlight_papers(save_dir, year, base_url=None, start_page=1,
                                time_step_in_seconds=10, downloader='IDM',
                                proxy_ip_port=None):
    """Download AISTATS spotlight papers from OpenReview.

    Args:
        save_dir (str): Destination directory for downloaded files.
        year (int): Conference year supported by the configured source.
        base_url (str | None): Conference page URL; None selects the configured URL for the requested year. Defaults to
            None.
        start_page (int): First page to process in each selected OpenReview paper group. Defaults to 1.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 10.
        downloader (str | None): Download backend: 'IDM' or None for browser downloads. Defaults to 'IDM'.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.

    Raises:
        ValueError: No default URL is configured for the requested year and paper type.
    """
    group_id_dict = {
        2026: "tab-accept-spotlight",
    }
    if base_url is None:
        if year in group_id_dict:
            base_url = 'https://openreview.net/group?id=aistats.org/AISTATS/' \
                f'{year}/Conference#{group_id_dict[year]}'
        else:
            raise ValueError('the website url is not given for this year!')
    print(f'Downloading AISTATS-{year} spotlight papers...')
    no_pages_year = []
    save_dir = os.path.join(save_dir, 'spotlight') 
    download_papers_given_url_and_group_id(
        save_dir=save_dir,
        year=year,
        base_url=base_url,
        group_id=group_id_dict[year].replace('tab-', ''),
        conference='AISTATS',
        start_page=start_page,
        time_step_in_seconds=time_step_in_seconds,
        downloader=downloader,
        proxy_ip_port=proxy_ip_port,
        is_have_pages=(year not in no_pages_year),
        is_need_click_group_button=(year == 2018)
    )



if __name__ == '__main__':
    year = 2026
    download_paper(
        year,
        rf'D:\AISTATS_{year}',
        is_download_supplement=True,
        time_step_in_seconds=25,
        downloader='IDM',
        source='openreview'
    )
    # move_main_and_supplement_2_one_directory(
    #     main_path=rf'D:\AISTATS_{year}\main_paper',
    #     supplement_path=rf'D:\AISTATS_{year}\supplement',
    #     supp_pdf_save_path=rf'D:\AISTATS_{year}\supplement_pdf'
    # )
    pass
