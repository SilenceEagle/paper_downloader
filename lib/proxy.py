"""
proxy.py
20230228
"""
from selenium.webdriver.common.proxy import Proxy, ProxyType
import urllib


def get_proxy(ip_port: str):
    """Create a manual Selenium HTTP and HTTPS proxy configuration.

    Args:
        ip_port (str): Proxy host and port without a protocol prefix, such as '127.0.0.1:7890'.

    Returns:
        selenium.webdriver.common.proxy.Proxy: Manual HTTP and HTTPS proxy configuration.

    Examples:
        capabilities = webdriver.DesiredCapabilities.CHROME.copy()
        proxy = get_proxy('127.0.0.1:7890')
        proxy.add_to_capabilities(capabilities)
        driver = webdriver.Chrome(
            service=Service(chromedriver_path),
            desired_capabilities=capabilities,
        )
    """
    proxy = Proxy()
    proxy.proxy_type = ProxyType.MANUAL
    proxy.http_proxy = ip_port
    proxy.ssl_proxy = ip_port
    return proxy


def set_proxy_4_urllib_request(ip_port: str):
    """Configure the process-wide urllib proxy and return its address mapping.

    Args:
        ip_port (str | None): Proxy address with an optional HTTP prefix; None leaves the opener unchanged.

    Returns:
        dict[str, str] | None: HTTP and HTTPS proxy mapping, or None when no address is supplied.
    """
    if ip_port is None:
        proxies = None
    else:
        if not ip_port.startswith('http'):
            ip_port = 'http://' + ip_port
        proxies = {
            'http': ip_port,
            'https': ip_port
        }
        proxy_support = urllib.request.ProxyHandler(proxies)
        opener = urllib.request.build_opener(proxy_support)
        urllib.request.install_opener(opener)
    return proxies


def get_proxy_4_requests(ip_port: str):
    """Build a requests-compatible HTTP and HTTPS proxy mapping.

    Args:
        ip_port (str | None): Proxy address with an optional HTTP prefix; None selects default networking.

    Returns:
        dict[str, str] | None: HTTP and HTTPS proxy mapping, or None when no address is supplied.
    """
    if ip_port is None:
        proxies = None
    else:
        if not ip_port.startswith('http'):
            ip_port = 'http://' + ip_port
        proxies = {
            'http': ip_port,
            'https': ip_port
        }
    return proxies


if __name__ == "__main__":
    # get my ip
    import json
    set_proxy_4_urllib_request('127.0.0.1:7897')
    url = "http://ip-api.com/json"  # ipv4
    response = urllib.request.urlopen(url)
    data = json.load(response)
    if data['status'] == 'success':
        ip = data['query']
        print(f'ip: {ip}')
        print(f'details: {data}')
    else:
        print(f'failed, try agin: {data}')



