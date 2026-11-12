"""paper_downloader_CORL.py"""
import os
import sys
from typing import Optional, Sequence, Union

root_folder = os.path.abspath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(root_folder)
import lib.pmlr as pmlr
import lib.openreview as openreview
from lib import graceful_exit


def download_paper(
    year: int,
    save_dir: str,
    is_download_supplement: bool = False,
    time_step_in_seconds: Union[int, float] = 5,
    downloader: Optional[str] = 'IDM',
    source: Optional[str] = None,
    proxy_ip_port: Optional[str] = None,
    paper_types: Optional[Union[str, Sequence[str]]] = None,
    start_page: int = 1,
) -> bool:
    """Download CoRL papers from PMLR or OpenReview.

    Args:
        year (int): Conference year, for example 2026.
        save_dir (str): Destination directory. OpenReview papers from 2025
            onwards are saved in separate paper-type subdirectories.
        is_download_supplement (bool): Download supplements from PMLR.
            OpenReview downloads main papers only. Defaults to False.
        time_step_in_seconds (int | float): Delay between download requests.
            Defaults to 5 seconds.
        downloader (str | None): 'IDM' or None; None uses browser downloads for OpenReview
            and Python requests for PMLR. Defaults to 'IDM'.
        source (str | None): 'pmlr' or 'openreview'. None selects PMLR when
            the year has a known volume, otherwise OpenReview.
        proxy_ip_port (str | None): Proxy address, for example
            '127.0.0.1:7890'. Defaults to None.
        paper_types (str | Sequence[str] | None): OpenReview paper types.
            Use 'oral' or 'poster' for 2023 and 2025, 'accept' for 2024,
            and 'oral', 'spotlight', or 'poster' for 2026. None selects all
            types for the year. Ignored for PMLR.
        start_page (int): First page to process in each OpenReview group.
            Must be at least 1. Defaults to 1. Ignored for PMLR.

    Returns:
        bool: True after processing the selected source, or False if stopped
        before starting the modern OpenReview workflow.

    Raises:
        ValueError: The source, year, paper type, or starting page is invalid.
    """
    if source not in (None, 'pmlr', 'openreview'):
        raise ValueError(f'Unsupported source: {source!r}. Use pmlr, openreview, or None.')

    CORL_year_dict = {
        2025: 305,
        2024: 270,
        2023: 229,
        2022: 205,
        2021: 164,
        2020: 155,
        2019: 100,
        2018: 87,
        2017: 78
    }
    postfix = f'CORL_{year}'

    if source != 'openreview':
        if year in CORL_year_dict.keys():  # download from pmlr
            volume = f'v{CORL_year_dict[year]}'
            pmlr.download_paper_given_volume(
                volume=volume,
                save_dir=save_dir,
                postfix=postfix,
                is_download_supplement=is_download_supplement,
                time_step_in_seconds=time_step_in_seconds,
                downloader=downloader
            )
            return True
        elif source == 'pmlr':
            raise ValueError(f'Not found CoRL {year} in pmlr!')

    # try to download from openreview
    base_url = f'https://openreview.net/group?id=robot-learning.org/'\
               f'CoRL/{year}/Conference'
    corlGroups = {
        2023: {'oral': 'accept--oral-', 'poster': 'accept--poster-'},
        2024: {'accept': 'accept'},
        2025: {'oral': 'oral', 'poster': 'poster'},
        2026: {'oral': 'oral', 'spotlight': 'spotlight', 'poster': 'poster'},
    }
    if year not in corlGroups:
        raise ValueError(f'No OpenReview configuration for CoRL {year}. Supported years: {list(corlGroups)}')
    validGroups = corlGroups[year]
    if paper_types is None:
        groupsToDownload = list(validGroups)
    elif isinstance(paper_types, str):
        groupsToDownload = [paper_types]
    else:
        groupsToDownload = list(paper_types)
    if not groupsToDownload:
        raise ValueError('paper_types must contain at least one OpenReview paper type.')
    if isinstance(start_page, bool) or not isinstance(start_page, int) or start_page < 1:
        raise ValueError(f'start_page must be an integer >= 1, but got {start_page!r}')
    # Validate every group before creating directories or launching a browser.
    for groupId in groupsToDownload:
        if groupId not in validGroups:
            raise ValueError(f'No {groupId!r} papers for CoRL {year}. Valid types: {list(validGroups)}')

    if year >= 2025:
        if graceful_exit.is_stop_requested():
            print('Stop requested, skip CoRL OpenReview downloads.')
            return False
        # Share one browser across the selected CoRL paper types.
        browserDriver = openreview.get_driver(proxy_ip_port=proxy_ip_port)
        try:
            for groupId in groupsToDownload:
                if graceful_exit.is_stop_requested():
                    print('Stop requested, skip remaining CoRL paper types.')
                    break
                groupSaveDir = os.path.join(save_dir, groupId)
                os.makedirs(groupSaveDir, exist_ok=True)
                print(f'Downloading CoRL {year} {groupId} papers from page {start_page}...')
                openreview.download_corl_papers_given_url_and_group_id(
                    save_dir=groupSaveDir,
                    year=year,
                    base_url=base_url,
                    group_id=validGroups[groupId],
                    conference='CORL',
                    start_page=start_page,
                    time_step_in_seconds=time_step_in_seconds,
                    downloader=downloader,
                    proxy_ip_port=proxy_ip_port,
                    browserDriver=browserDriver,
                )
        finally:
            try:
                browserDriver.quit()
            except Exception as exc:
                print(f'Could not close the CoRL OpenReview browser: {exc}')
        return True

    # Preserve the older OpenReview page layout and destination directories.
    for groupId in groupsToDownload:
        gid = validGroups[groupId]
        print(f'Downloading CoRL {year} {groupId} papers from page {start_page}...')
        openreview.download_papers_given_url_and_group_id(
            save_dir=save_dir,
            year=year,
            base_url=f'{base_url}#{gid}',
            group_id=gid,
            conference='CORL',
            start_page=start_page,
            time_step_in_seconds=time_step_in_seconds,
            downloader=downloader,
            proxy_ip_port=proxy_ip_port
        )
    return True


if __name__ == '__main__':
    year = 2026
    download_paper(
        year,
        rf'D:\CORL\CORL_{year}',
        is_download_supplement=False,
        time_step_in_seconds=30,
        downloader=None,
        source='openreview',
        paper_types=None,  # All types; use 'oral' or ['oral', 'spotlight'] to filter.
        start_page=1,
        # downloader = None
    )
    pass
