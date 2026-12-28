"""Shopee VN product resolution and ephemeral, captioned affiliate exports."""
import json
import os
import time
import re
import subprocess
import tempfile
import threading
from pathlib import Path

import requests
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from hpt.sources.shopee import gallery, shop_clip


class ShopeeExport(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    task_id: str = Field(min_length=1, max_length=128)
    dialogue: str = Field(min_length=1, max_length=1500)
    clip_product: str = Field(default='', max_length=64)
    clip_url: str = Field(default='', max_length=2048)
    rights_confirmed: bool


def product_ids(link):
    match = re.fullmatch(
        r'https://(?:www\.|m\.)?shopee\.vn/(?:product/([1-9][0-9]{0,18})/|[^/?#]+-i\.([1-9][0-9]{0,18})\.)([1-9][0-9]{0,18})/?(?:[?#].*)?',
        link.strip()[:2048],
    )
    if not match or len(link) > 2048:
        raise HTTPException(422, 'Dán link đầy đủ của sản phẩm trên shopee.vn')
    return match[1] or match[2], match[3]


def download(url, limit):
    try:
        with requests.get(url, stream=True, timeout=(4, 10), allow_redirects=False) as response:
            if url.startswith('https://shopee.vn/product/') and response.status_code in (301, 302, 303, 307, 308, 401, 403, 404, 410):
                raise HTTPException(404, 'Không có dữ liệu sản phẩm công khai')
            if response.status_code == 200:
                data = bytearray()
                for block in response.iter_content(65536):
                    data.extend(block)
                    if len(data) > limit:
                        raise HTTPException(413, 'Tư liệu Shopee vượt giới hạn')
                return bytes(data)
    except requests.RequestException:
        pass
    raise HTTPException(502, 'Không đọc được tư liệu công khai từ Shopee')


def _lookup_json(url, seconds):
    deadline = time.monotonic() + seconds
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(url, stream=True, allow_redirects=False, timeout=(seconds / 3, seconds * 2 / 3),
                             headers={'Accept': 'application/json', 'Accept-Language': 'vi-VN'}) as response:
                if response.status_code != 200:
                    return {}
                body = bytearray()
                for block in response.iter_content(16384):
                    body.extend(block)
                    if len(body) > 2_000_000 or time.monotonic() > deadline:
                        return {}
                result = json.loads(body)
                return result if isinstance(result, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _catalog_item(shop, item):
    origin = os.getenv('HOTRADAR_ORIGIN', '').rstrip('/')
    if origin != 'http://127.0.0.1:8787':
        return None
    pid = f'1__{item}__{shop}'
    row = _lookup_json(f'{origin}/api/product/{pid}', 1)
    if row.get('pid') == pid and row.get('platform') == 1:
        product = _capture(row, shop, item, row.get('thumb'))
        if product:
            return product

    # Only the public numeric IDs leave the gateway. Never forward the pasted URL.
    detail = _lookup_json(f'https://apiv3.beecost.vn/product/detail?product_base_id={pid}', 5)
    data = detail.get('data')
    row = data.get('product_base') if isinstance(data, dict) else None
    if (isinstance(row, dict) and row.get('product_base_id') == pid
            and str(row.get('platform_id')) == '1'
            and str(row.get('shop_id_platform')) == shop
            and str(row.get('product_id_platform')) == item):
        return _capture(row, shop, item, row.get('url_thumbnail'), row.get('url_images'))
    return None


def _capture(row, shop, item, thumb, images=None):
    urls = [thumb, *(images[:24] if isinstance(images, list) else [])]
    files = gallery({'images': [u for u in urls if isinstance(u, str) and u.startswith('https://')]})
    name = row.get('name')
    if not files or not isinstance(name, str) or len(name.strip()) < 3:
        return None
    description = row.get('description')
    price = row.get('price')
    return dict(shopid=shop, itemid=item, name=name.strip()[:220],
                description=description[:2500] if isinstance(description, str) else '',
                price=price if type(price) in (int, float) and 0 < price < 100_000_000 else None,
                image=files[0], images=files)


def public_item(shop, item):
    product = _catalog_item(shop, item)
    if product:
        return product
    page = download(f'https://shopee.vn/product/{shop}/{item}', 2_000_000).decode('utf-8', 'replace')
    for block in re.findall(r'''<script[^>]*type=["']application/ld\+json["'][^>]*>(.*?)</script>''', page, re.S | re.I):
        try:
            data = json.loads(block)
        except (ValueError, RecursionError):
            continue
        for product in data if isinstance(data, list) else [data]:
            if not isinstance(product, dict) or product.get('@type') != 'Product':
                continue
            name = product.get('name')
            images = product.get('image')
            files = gallery({'images': images if isinstance(images, list) else [images]})
            if not files or not isinstance(name, str) or len(name.strip()) < 3:
                continue
            offers = product.get('offers')
            video = product.get('video')
            return dict(shopid=shop, itemid=item, name=name[:220], description=str(product.get('description') or '')[:2500],
                        price=offers.get('price') if isinstance(offers, dict) else None,
                        image=files[0], images=files, video_info={'url': video.get('contentUrl')} if isinstance(video, dict) else {})
    raise HTTPException(404, 'Mở sản phẩm bằng tiện ích Shopee và gửi về Muse, rồi thử lại.')


_exports = threading.BoundedSemaphore(2)


def render_export(source, dialogue, clip=''):
    if not _exports.acquire(blocking=False):
        raise HTTPException(429, 'Đang xuất video khác, vui lòng thử lại sau')
    try:
        with tempfile.TemporaryDirectory(prefix='muse-affiliate-') as folder:
            work = Path(folder)
            inputs = ['-i', str(Path(source).resolve())]
            scale = 'scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2,setsar=1'
            filters = f'[0:v]{scale}[base];'
            if clip:
                if not shop_clip({'video_info': {'url': clip}}):
                    raise HTTPException(422, 'Video shop không hợp lệ')
                (work / 'shop.mp4').write_bytes(download(clip, 32 * 1024 * 1024))
                inputs += ['-protocol_whitelist', 'file', '-f', 'mov', '-i', 'shop.mp4']
                filters += (f'[1:v]trim=duration=4,setpts=PTS-STARTPTS+4/TB,{scale}[clip];'
                            '[base][clip]overlay=eof_action=pass:enable=between(t\\,4\\,8)[mix];')
            words = re.sub(r'[{}<>\\\x00-\x1f]', ' ', dialogue).split()
            if not words:
                raise HTTPException(422, 'Thiếu lời thoại')
            def stamp(index):
                millis = round(15000 * min(index, len(words)) / len(words))
                return f'00:00:{millis // 1000:02},{millis % 1000:03}'
            (work / 'captions.srt').write_text(''.join(
                f'{index // 7 + 1}\n{stamp(index)} --> {stamp(index + 7)}\n{" ".join(words[index:index+7])}\n\n'
                for index in range(0, len(words), 7)), encoding='utf-8')
            filters += ('[mix]' if clip else '[base]') + "subtitles=captions.srt:force_style='FontSize=14,MarginV=48,Outline=1'[out]"
            subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-filter_complex_threads', '2', *inputs,
                            '-filter_complex', filters, '-map', '[out]', '-map', '0:a?', '-t', '15', '-threads', '2',
                            '-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                            '-movflags', '+faststart', 'result.mp4'], cwd=work, timeout=90, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return (work / 'result.mp4').read_bytes()
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(503, 'Không xuất được video, kiểm tra FFmpeg hoặc bỏ clip shop') from None
    finally:
        _exports.release()
