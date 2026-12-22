"""IP별 조회 제한. 크롤링 때문에 Yahoo·OpenDART가 이 서버를 차단하는 것을 막는다.

- 1분 규칙은 모든 조회를, 1시간·하루 규칙은 외부 API를 실제로 부른 조회만 센다.
  캐시로 답할 수 있는 종목은 많이 봐도 외부 부담이 없기 때문이다.
- '서로 다른 종목 수'로 센다. 비교 탭에서 같은 종목의 기간만 바꿔 보는 것은 정상 사용이다.
  대신 같은 종목을 끝없이 반복하는 요청은 REPEAT_FACTOR배에서 막는다.
- 횟수는 메모리에만 두고(재시작하면 0부터), 정지 기록은 DB(ip_bans)에 남긴다.
"""

import math
import threading
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone

from flask import Blueprint, g, jsonify, request

import db
import monitor
import prices
import upstream

Rule = namedtuple("Rule", "window limit ban label")

REQUEST_RULES = [Rule(60, 20, 10 * 60, "1분에 20종목 초과")]
# 여러 규칙에 함께 걸리면 앞의 것(정지가 긴 것)을 적용한다
FETCH_RULES = [
    Rule(24 * 3600, 150, 24 * 3600, "하루에 새 종목 150개 초과"),
    Rule(3600, 60, 3600, "1시간에 새 종목 60개 초과"),
]
REPEAT_FACTOR = 5

ENDPOINTS = {"api_ratios", "api_financials", "api_compare"}

bp = Blueprint("limits", __name__)

_requests = {}  # 클라이언트 키 -> [(시각, 종목), ...]
_fetches = {}
_last_sweep = 0.0
_lock = threading.Lock()


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _sweep(now):
    """오래된 기록을 1분에 한 번 비운다(접속이 끊긴 IP가 메모리에 남지 않게)."""
    global _last_sweep
    if now - _last_sweep < 60:
        return
    _last_sweep = now
    for store, rules in ((_requests, REQUEST_RULES), (_fetches, FETCH_RULES)):
        keep = max(r.window for r in rules)
        for key in list(store):
            store[key] = [e for e in store[key] if now - e[0] < keep]
            if not store[key]:
                del store[key]


def _record(store, rules, key, tickers):
    """조회를 기록하고 기준을 넘었으면 정지시킨다. 정지시켰거나 이미 정지 중이면 True."""
    now = time.time()
    with _lock:
        _sweep(now)
        events = store.setdefault(key, [])
        events.extend((now, t) for t in tickers)
        for rule in rules:
            recent = [t for ts, t in events if now - ts < rule.window]
            if len(set(recent)) > rule.limit or len(recent) > rule.limit * REPEAT_FACTOR:
                if not db.active_ban_until(key, _iso(now)):
                    db.add_ban(key, rule.label, _iso(now), _iso(now + rule.ban))
                return True
    return False


def _tickers():
    if request.endpoint == "api_compare":
        names = [q.strip() for q in request.args.get("tickers", "").split(",") if q.strip()]
        names = names[: prices.MAX_TICKERS]  # 더 많으면 조회 없이 오류로 끝난다
    else:
        names = [request.view_args["ticker"]]
    return [n.strip().upper()[:50] for n in names] or [""]


def _blocked(until):
    left = max(1, math.ceil(datetime.fromisoformat(until).timestamp() - time.time()))
    minutes = math.ceil(left / 60)
    wait = f"{minutes}분" if minutes <= 60 else f"{math.ceil(minutes / 60)}시간"
    resp = jsonify({"error": f"조회가 많아 잠시 제한되었습니다. 약 {wait} 뒤 다시 이용해 주세요."})
    resp.status_code = 429
    resp.headers["Retry-After"] = str(left)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _before():
    if request.endpoint not in ENDPOINTS or monitor.is_admin():
        return None
    key = monitor.client_key()
    until = db.active_ban_until(key, _iso(time.time()))
    if until:
        g.skip_log = True  # 정지 중에 계속 두드리는 요청까지 남기면 접속 로그가 묻힌다
        return _blocked(until)
    if _record(_requests, REQUEST_RULES, key, _tickers()):
        return _blocked(db.active_ban_until(key, _iso(time.time())))
    return None


def _after(resp):
    fetched = g.get("fetched")
    if fetched and not monitor.is_admin():
        _record(_fetches, FETCH_RULES, monitor.client_key(), fetched)
    return resp


# ---------- 관리자 API ----------


@bp.after_request
def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.get("/api/admin/limits")
def status():
    if not monitor.is_admin():
        return jsonify({"error": "로그인이 필요합니다."}), 401
    now = _iso(time.time())
    return jsonify({
        "dart_calls": upstream.dart_calls_today(),
        "dart_cap": upstream.DART_DAILY_CAP,
        "yahoo_pause_left": upstream.yahoo_pause_left(),
        "bans": [{**b, "active": b["until"] > now} for b in db.list_bans(50)],
    })


@bp.post("/api/admin/unban")
def unban():
    if not monitor.is_admin():
        return jsonify({"error": "로그인이 필요합니다."}), 401
    body = request.get_json(silent=True)
    key = body.get("key") if isinstance(body, dict) else None
    if not isinstance(key, str):
        return jsonify({"error": "해제할 IP가 없습니다."}), 400
    with _lock:
        # 횟수도 비운다. 남겨 두면 다음 조회에서 곧바로 다시 정지된다.
        _requests.pop(key, None)
        _fetches.pop(key, None)
        db.end_ban(key, _iso(time.time()))
    return jsonify({"ok": True})


def init_app(app):
    app.register_blueprint(bp)
    app.before_request(_before)
    app.after_request(_after)
    upstream.init()
    db.prune_bans(_iso(time.time() - timedelta(days=monitor.RETENTION_DAYS).total_seconds()))
