"""訪客真正嘅 IP。

公網 request 全部經反向代理入嚟，Django 見到嘅 REMOTE_ADDR 永遠係代理部機。代理會將訪客 IP
放喺 header（Cloudflare 係 `CF-Connecting-IP`），但 header 任何人都可以自己加 —— gunicorn bind
0.0.0.0，LAN 上直連嘅人想扮邊個 IP 都得。所以淨係 REMOTE_ADDR 係 config 列明嘅代理
（`django.trusted_proxies`）先信個 header；冇設定就一律用 REMOTE_ADDR。
"""

import ipaddress

from django.conf import settings


def client_ip(request):
    remote = (request.META.get('REMOTE_ADDR') or '').strip()
    header = getattr(settings, 'CLIENT_IP_HEADER', '')
    if header and remote in getattr(settings, 'TRUSTED_PROXIES', ()):
        # 有幾個值（X-Forwarded-For 成條鏈）就用最尾嗰個：最尾係最近嗰個可信代理加嘅，前面嘅訪客自己寫得
        value = (request.META.get(header) or '').split(',')[-1].strip()
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            pass
    return remote


def client_net(request):
    """限次數用嘅「同一個訪客」：IPv4 就係個 IP，IPv6 就係成個 /64。

    IPv6 用戶手上通常有成個 /64（2^64 個地址），逐個 IP 計數嘅話換個地址就由零計過。
    """
    ip = client_ip(request)
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if address.version == 6:
        return str(ipaddress.ip_network(f'{address}/64', strict=False).network_address) + '/64'
    return ip


def is_direct_lan(request):
    """直接由屋企網絡（或者本機）連入嚟、唔經代理。

    設咗 `django.trusted_proxies` 嘅話外面嘅人扮唔到：公網 request 嘅 REMOTE_ADDR 一定係代理。
    冇設定就分唔到代理同其他 LAN 機，經代理入嚟嘅都會當係直連（佢哋全部共用代理個 IP 嘅計數）。
    """
    remote = (request.META.get('REMOTE_ADDR') or '').strip()
    if remote in getattr(settings, 'TRUSTED_PROXIES', ()):
        return False
    try:
        address = ipaddress.ip_address(remote)
    except ValueError:
        return False
    return address.is_private or address.is_loopback
