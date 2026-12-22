"""외부 API(Yahoo Finance, OpenDART) 호출 보호.

- Yahoo가 요청 제한(429)을 알리면 일정 시간 호출을 멈춘다. 막힌 상태에서 계속 부르면 차단이 길어진다.
- OpenDART는 키 하나당 하루 호출 한도가 있으므로, 그보다 낮은 자체 상한까지만 부른다.
- 웹 요청 처리 중 외부 호출이 생긴 종목을 g.fetched에 모아 둔다(IP별 제한 limits.py가 쓴다).

멈춘 동안에도 캐시에 있는 종목은 평소처럼 보인다.
"""

import math
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
from flask import g, has_request_context
from yfinance.config import YfConfig
from yfinance.exceptions import YFRateLimitError, YFTickerMissingError

import db

# yfinance는 기본적으로 요청 제한·네트워크 오류를 숨기고 빈 표를 준다. 그러면 실패를 '데이터 없음'으로
# 알고 캐시의 정상 값을 빈 값으로 덮어쓰게 되므로 오류를 그대로 받는다.
# (재무제표가 원래 없는 ETF 등은 이 설정에서도 오류가 아니라 빈 표로 온다.)
YfConfig.debug.hide_exceptions = False

YAHOO_PAUSE_SEC = 30 * 60
DART_DAILY_CAP = 15000

_KST = ZoneInfo("Asia/Seoul")
_DART_KEY = "dart_calls:"

_yahoo_paused_until = 0.0
_lock = threading.Lock()


class UpstreamPaused(Exception):
    """외부 API 호출을 스스로 멈춘 상태. 메시지는 사용자에게 그대로 보인다."""


def note_fetch(ticker):
    """이번 웹 요청이 ticker 때문에 외부 API를 불렀다고 표시한다."""
    if has_request_context():
        # 005930 / 005930.KS / 005930.KQ는 같은 종목으로 센다
        g.setdefault("fetched", set()).add(re.sub(r"\.K[SQ]$", "", ticker.upper()))


# ---------- Yahoo ----------


def yahoo_pause_left():
    return max(0, math.ceil(_yahoo_paused_until - time.time()))


def check_yahoo():
    left = yahoo_pause_left()
    if left:
        raise UpstreamPaused(
            f"Yahoo Finance 요청 제한으로 새 데이터를 받을 수 없습니다. 약 {math.ceil(left / 60)}분 뒤 다시 시도해 주세요."
        )


@contextmanager
def yahoo(ticker):
    """yfinance 호출을 감싼다. 멈춘 상태면 부르지 않고, 요청 제한을 받으면 멈춘다."""
    global _yahoo_paused_until
    check_yahoo()
    note_fetch(ticker)
    try:
        yield
    except YFRateLimitError as e:
        with _lock:
            _yahoo_paused_until = time.time() + YAHOO_PAUSE_SEC
        print(f"Yahoo rate limited: pausing calls for {YAHOO_PAUSE_SEC}s", flush=True)
        try:
            check_yahoo()
        except UpstreamPaused as paused:
            raise paused from e


def history(t, **kwargs):
    """t.history(). 없는 종목이거나 그 기간에 시세가 없으면 오류 대신 빈 DataFrame."""
    try:
        return t.history(**kwargs)
    except YFTickerMissingError:
        return pd.DataFrame()
    except Exception as e:
        if getattr(getattr(e, "response", None), "status_code", None) == 404:
            return pd.DataFrame()
        raise


# ---------- OpenDART ----------


def _dart_key():
    return _DART_KEY + datetime.now(_KST).strftime("%Y-%m-%d")


def dart_calls_today():
    return int(db.get_kv(_dart_key()) or 0)


def spend_dart():
    """OpenDART를 한 번 부르기 직전에 호출한다. 오늘 상한에 닿았으면 UpstreamPaused."""
    if not db.bump_counter(_dart_key(), DART_DAILY_CAP):
        raise UpstreamPaused("오늘 OpenDART 조회 한도에 도달해 새 재무제표를 받을 수 없습니다. 내일 다시 시도해 주세요.")


def dart_exhausted():
    """OpenDART가 한도 초과(020)를 알렸다. 오늘은 더 부르지 않는다."""
    db.set_kv(_dart_key(), str(DART_DAILY_CAP))


def init():
    db.delete_old_counters(_DART_KEY, _dart_key())
