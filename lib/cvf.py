"""
cvf.py
20210617
"""

import urllib
from bs4 import BeautifulSoup
from tqdm import tqdm
from slugify import slugify
from .my_request import urlopen_with_retry


def get_paper_dict_list(url=None, content=None, group_name=None, timeout=10):
    """Parse CVF paper metadata from a proceedings page or cached HTML.

    Args:
        url (str | None): Proceedings page URL, also used to resolve relative paper links. Defaults to None.
        content (bytes | str | None): Cached HTML to parse; None fetches the page from url. Defaults to None.
        group_name (str | None): Optional category stored in the group field of each paper record. Defaults to None.
        timeout (int | float): Legacy timeout option; the current implementation does not forward it. Defaults to 10.

    Returns:
        tuple[list[dict[str, str]], bytes | str]: Paper records and their source HTML. Records contain 'title', 'main
            link', 'supplemental link', 'arxiv', and optionally 'group'.

    Raises:
        ValueError: Neither url nor content is provided.
    """
    if url is None and content is None:
        raise ValueError('''one of "url" and "content" should be provide!!!''')
    paper_dict_list = []
    paper_dict = {'title': '', 'main link': '', 'supplemental link': '', 'arxiv': ''} if group_name is None else \
        {'group': group_name, 'title': '', 'main link': '', 'supplemental link': '', 'arxiv': ''}

    if content is None:
        headers = {
            'User-Agent':
                'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:23.0) Gecko/20100101 Firefox/23.0'}
        content = urlopen_with_retry(url=url, headers=headers)
    soup = BeautifulSoup(content, 'html5lib')
    paper_list_bar = tqdm(soup.find('div', {'id': 'content'}).find_all(['dd', 'dt']))
    paper_index = 0
    for paper in paper_list_bar:
        is_new_paper = False

        # get title
        try:
            if 'dt' == paper.name and 'ptitle' == paper.get('class')[0]:  # title:
                title = slugify(paper.text.strip())
                paper_dict['title'] = title
                paper_index += 1
                paper_list_bar.set_description_str(f'Collecting paper {paper_index}: {title}')
            elif 'dd' == paper.name:
                all_as = paper.find_all('a')
                for a in all_as:
                    if 'pdf' == slugify(a.text.strip()):
                        main_link = urllib.parse.urljoin(url, a.get('href'))
                        paper_dict['main link'] = main_link
                        is_new_paper = True
                    elif 'supp' == slugify(a.text.strip()):
                        supp_link = urllib.parse.urljoin(url, a.get('href'))
                        paper_dict['supplemental link'] = supp_link
                    elif 'arxiv' == slugify(a.text.strip()):
                        arxiv = urllib.parse.urljoin(url, a.get('href'))
                        paper_dict['arxiv'] = arxiv
                        break
        except Exception as e:
            print(f'Warning: {str(e)}')

        if is_new_paper:
            paper_dict_list.append(paper_dict.copy())
            paper_dict['title'] = ''
            paper_dict['main link'] = ''
            paper_dict['supplemental link'] = ''
            paper_dict['arxiv'] = ''

    return paper_dict_list, content


