"""Source adapters. Each module exposes `collect(...) -> list[dict]` of rows."""

from . import shopee, tiktok_ads  # noqa: F401

SOURCES = {
    "shopee": shopee,
    "tiktok": tiktok_ads,
}


def get(name):
    return SOURCES[name.lower()]
