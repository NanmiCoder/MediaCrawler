# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/tests/test_bilibili_wbi_comment_retry.py
# GitHub: https://github.com/NanmiCoder
# Licensed under NON-COMMERCIAL LEARNING LICENSE 1.1
#
# 声明：本代码仅供学习和研究目的使用。使用者应遵守以下原则：
# 1. 不得用于任何商业用途。
# 2. 使用时应遵守目标平台的使用条款和robots.txt规则。
# 3. 不得进行大规模爬取或对平台造成运营干扰。
# 4. 应合理控制请求频率，避免给目标平台带来不必要的负担。
# 5. 不得用于任何非法或不当的用途。
#
# 详细许可条款请参阅项目根目录下的LICENSE文件。
# 使用本代码即表示您同意遵守上述原则和LICENSE中的所有条款。

"""B 站评论 WBI 签名失败时的回归测试。

/x/v2/reply/wbi/main 必须继续走现有 WBI 签名。签名过期返回 code=-403 时，
先丢掉 localStorage 里的 img_key/sub_key，从 /x/web-interface/nav 重新取再签一次，
然后继续翻页。翻页请求失败不能当成评论已经结束。

不发真实网络请求：httpx 客户端被替换。
"""

from __future__ import annotations

import inspect
import logging
from hashlib import md5
from urllib.parse import parse_qsl, urlsplit, urlencode

import httpx
import pytest

from media_platform.bilibili.client import BilibiliClient
from media_platform.bilibili.exception import DataFetchError
from media_platform.bilibili.help import BilibiliSign

STALE_IMG = "a" * 32
STALE_SUB = "b" * 32
FRESH_IMG = "c" * 32
FRESH_SUB = "d" * 32
VIDEO_ID = "115961164271702"


def _wbi_png(key: str) -> str:
    return f"https://i0.hdslb.com/bfs/wbi/{key}.png"


def _storage(img_key: str, sub_key: str) -> dict:
    return {"wbi_img_urls": f"{_wbi_png(img_key)}-{_wbi_png(sub_key)}"}


def _nav_payload() -> dict:
    return {
        "code": 0,
        "data": {
            "wbi_img": {
                "img_url": _wbi_png(FRESH_IMG),
                "sub_url": _wbi_png(FRESH_SUB),
            }
        },
    }


def _comment_page(rpids: list[int], next_cursor: int, is_end: bool) -> dict:
    return {
        "code": 0,
        "data": {
            "cursor": {"is_end": is_end, "next": next_cursor},
            "replies": [{"rpid": rpid, "rcount": 0} for rpid in rpids],
        },
    }


def _signature_kind(query: str) -> str:
    parsed = dict(parse_qsl(query, keep_blank_values=True))
    rid = parsed.pop("w_rid", None)
    if not rid:
        return "unsigned"
    signed_query = urlencode(dict(sorted(parsed.items())))
    for name, img_key, sub_key in (
        ("stale", STALE_IMG, STALE_SUB),
        ("fresh", FRESH_IMG, FRESH_SUB),
    ):
        salt = BilibiliSign(img_key, sub_key).get_salt()
        expect = md5((signed_query + salt).encode()).hexdigest()
        if rid == expect:
            return name
    return "unknown"


class _FakePage:
    def __init__(self, storage: dict):
        self.storage = storage
        self.evaluate_calls = 0

    async def evaluate(self, script):
        self.evaluate_calls += 1
        return self.storage


class _FakeAsyncClient:
    def __init__(self, handler):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def request(self, method, url, timeout=None, **kwargs):
        payload = self._handler(method, url)
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))


def _install_http(monkeypatch, handler) -> None:
    monkeypatch.setattr(
        "media_platform.bilibili.client.make_async_client",
        lambda **kwargs: _FakeAsyncClient(handler),
    )

    async def _sleep(_delay):
        return None

    monkeypatch.setattr("media_platform.bilibili.client.asyncio.sleep", _sleep)


def _make_client(storage: dict) -> tuple[BilibiliClient, _FakePage]:
    page = _FakePage(storage)
    client = object.__new__(BilibiliClient)
    client.proxy = None
    client.timeout = 5
    client.headers = {}
    client._host = "https://api.bilibili.com"
    client.playwright_page = page
    client._wbi_keys = None
    client._proxy_ip_pool = None
    return client, page


def _assert_signed_wbi_comment_api() -> None:
    source = inspect.getsource(BilibiliClient.get_video_comments)
    assert 'uri = "/x/v2/reply/wbi/main"' in source
    assert "enable_params_sign=False" not in source
    assert "/x/v2/reply/main" not in source.replace("/x/v2/reply/wbi/main", "")


@pytest.mark.asyncio
async def test_stale_wbi_keys_refresh_on_403_and_paging_continues(monkeypatch, caplog):
    """过期 key 签出 -403 后刷新 nav key，仍走签名 wbi 接口并继续翻页。"""
    _assert_signed_wbi_comment_api()
    events: list[tuple[str, str | None]] = []

    def handler(method, url):
        parts = urlsplit(url)
        if parts.path == "/x/web-interface/nav":
            events.append(("nav", None))
            return _nav_payload()
        if parts.path != "/x/v2/reply/wbi/main":
            raise AssertionError(f"switched off the signed WBI comment endpoint: {parts.path}")
        kind = _signature_kind(parts.query)
        query = dict(parse_qsl(parts.query))
        events.append((kind, query.get("next")))
        if kind == "unsigned":
            raise AssertionError("comment request was not WBI-signed")
        if kind == "stale":
            return {"code": -403, "message": "访问权限不足"}
        if kind != "fresh":
            raise AssertionError(f"signature did not match refreshed WBI keys: {kind}")
        if query.get("next") == "0":
            return _comment_page([1, 2], next_cursor=2, is_end=False)
        if query.get("next") == "2":
            return _comment_page([3, 4], next_cursor=0, is_end=True)
        raise AssertionError(f"unexpected comment cursor: {query.get('next')}")

    _install_http(monkeypatch, handler)
    client, page = _make_client(_storage(STALE_IMG, STALE_SUB))
    collected: list[int] = []

    async def callback(video_id, comments):
        assert video_id == VIDEO_ID
        collected.extend(comment["rpid"] for comment in comments)

    with caplog.at_level(logging.WARNING, logger="MediaCrawler"):
        result = await client.get_video_all_comments(
            video_id=VIDEO_ID,
            crawl_interval=0,
            callback=callback,
            max_count=50,
        )

    assert events == [("stale", "0"), ("nav", None), ("fresh", "0"), ("fresh", "2")]
    assert [comment["rpid"] for comment in result] == [1, 2, 3, 4]
    assert collected == [1, 2, 3, 4]
    assert page.evaluate_calls == 1
    assert any("Refreshing img_key/sub_key" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_persistent_rate_limit_does_not_end_comment_feed(monkeypatch, caplog):
    """code=-352 不刷新 key，也不把翻页失败当成 is_end。cursor 停在失败页。"""
    _assert_signed_wbi_comment_api()
    comment_cursors: list[str] = []

    def handler(method, url):
        parts = urlsplit(url)
        if parts.path == "/x/web-interface/nav":
            raise AssertionError("code=-352 must not force-refresh WBI keys")
        if parts.path != "/x/v2/reply/wbi/main":
            raise AssertionError(f"switched off the signed WBI comment endpoint: {parts.path}")
        query = dict(parse_qsl(parts.query))
        if not query.get("w_rid"):
            raise AssertionError("comment request was not WBI-signed")
        if _signature_kind(parts.query) == "unsigned":
            raise AssertionError("comment request was not WBI-signed")
        cursor = query["next"]
        comment_cursors.append(cursor)
        if len(comment_cursors) > 6:
            raise AssertionError("comment paging retried without a bound")
        if cursor == "0":
            return _comment_page([11, 12], next_cursor=2, is_end=False)
        if cursor == "2":
            return {"code": -352, "message": "风控校验失败"}
        raise AssertionError(f"cursor was not kept at the failed page: {cursor}")

    _install_http(monkeypatch, handler)
    client, _page = _make_client(_storage(FRESH_IMG, FRESH_SUB))
    collected: list[int] = []

    async def callback(video_id, comments):
        collected.extend(comment["rpid"] for comment in comments)

    with caplog.at_level(logging.ERROR, logger="MediaCrawler"):
        with pytest.raises(DataFetchError) as exc_info:
            await client.get_video_all_comments(
                video_id=VIDEO_ID,
                crawl_interval=0,
                callback=callback,
                max_count=50,
            )

    assert getattr(exc_info.value, "code", None) == -352
    assert comment_cursors == ["0", "2", "2", "2"]
    assert collected == [11, 12]
    error_logs = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert any(
        "Not the end of the comment feed" in message and "cursor next=2" in message and "cursor left unchanged" in message
        for message in error_logs
    )


@pytest.mark.asyncio
async def test_persistent_403_refreshes_keys_but_does_not_end_feed(monkeypatch, caplog):
    """刷新后仍然 -403 时停止在当前 cursor，并继续请求签名后的 wbi 接口。"""
    _assert_signed_wbi_comment_api()
    paths: list[str] = []

    def handler(method, url):
        parts = urlsplit(url)
        paths.append(parts.path)
        if len(paths) > 12:
            raise AssertionError("WBI refresh retry did not stop")
        if parts.path == "/x/web-interface/nav":
            return _nav_payload()
        if parts.path != "/x/v2/reply/wbi/main":
            raise AssertionError(f"switched off the signed WBI comment endpoint: {parts.path}")
        query = dict(parse_qsl(parts.query))
        if query.get("next") != "0" or not query.get("w_rid"):
            raise AssertionError(f"signed cursor/params changed: {query}")
        if _signature_kind(parts.query) == "unsigned":
            raise AssertionError("comment request was not WBI-signed")
        return {"code": -403, "message": "访问权限不足"}

    _install_http(monkeypatch, handler)
    client, _page = _make_client(_storage(STALE_IMG, STALE_SUB))

    with caplog.at_level(logging.ERROR, logger="MediaCrawler"):
        with pytest.raises(DataFetchError) as exc_info:
            await client.get_video_all_comments(
                video_id=VIDEO_ID,
                crawl_interval=0,
                callback=None,
                max_count=50,
            )

    assert getattr(exc_info.value, "code", None) == -403
    assert paths.count("/x/web-interface/nav") == 3
    assert paths.count("/x/v2/reply/wbi/main") == 6
    assert "/x/v2/reply/main" not in paths
    error_logs = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert any(
        "Not the end of the comment feed" in message and "cursor next=0" in message and "cursor left unchanged" in message
        for message in error_logs
    )
