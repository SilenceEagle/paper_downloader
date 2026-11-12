"""paper_downloader_COLT.py"""
import os
import sys
root_folder = os.path.abspath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(root_folder)
import lib.pmlr as pmlr


def download_paper(year, save_dir, is_download_supplement=False, time_step_in_seconds=5, downloader='IDM'):
    """Download COLT papers and available supplemental material.

    Args:
        year (int): Conference year supported by the configured source.
        save_dir (str): Destination directory for downloaded files.
        is_download_supplement (bool): Download available supplemental material. Defaults to False.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 5.
        downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to 'IDM'.

    Raises:
        ValueError: The requested year or source has no configured proceedings URL.
    """
    COLT_year_dict = {
        2026: 336,
        2025: 291,
        2024: 247,
        2023: 195,
        2022: 178,
        2021: 134,
        2020: 125,
        2019: 99,
        2018: 75,
        2017: 65,
        2016: 49,
        2015: 40,
        2014: 35,
        2013: 30,
        2012: 23,
        2011: 19
                      }
    if year in COLT_year_dict.keys():
        volume = f'v{COLT_year_dict[year]}'
    else:
        raise ValueError('''the given year's url is unknown !''')
    postfix = f'COLT_{year}'

    pmlr.download_paper_given_volume(
        volume=volume,
        save_dir=save_dir,
        postfix=postfix,
        is_download_supplement=is_download_supplement,
        time_step_in_seconds=time_step_in_seconds,
        downloader=downloader
    )


if __name__ == '__main__':
    year = 2026
    download_paper(
        year,
        rf'D:\COLT_{year}',
        is_download_supplement=False,
        time_step_in_seconds=15,
        downloader='IDM'
    )
    pass
