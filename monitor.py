"""접속 로그 기록과 관리자 모니터링 API.

누가(IP·브라우저) 무엇을 조회했는지 access_log 테이블에 남기고, 관리자 비밀번호로
로그인한 사람에게만 보여준다. 비밀번호는 환경변수(.env) ADMIN_PASSWORD이며,
비어 있으면 관리자 기능 전체가 꺼진다.
"""

import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, g, jsonify, request, session
from flask.sessions import SecureCookieSessionInterface

import db

KST = ZoneInfo("Asia/Seoul")

VISITOR_COOKIE = "vid"
# 쿠키로 들어온 값은 우리가 발급한 형식(uuid4 hex)일 때만 신뢰한다.
# 검증 없이 그대로 쓰면 아무 문자열이나 보내 visits 테이블을 부풀릴 수 있다.
_VISITOR_RE = re.compile(r"^[0-9a-f]{32}$")

_BOT_RE = re.compile(
    r"bot|crawl|spider|slurp|curl|wget|python-requests|httpx|okhttp|java/|go-http|"
    r"headless|phantom|puppeteer|playwright|lighthouse|monitor|uptime|pingdom|scan|"
    r"facebookexternalhit|preview|fetcher|feed",
    re.I,
)

# IP는 개인정보이므로 필요한 기간만 보관한다. 지난 행은 앱이 시작할 때 지운다(주 1회 재시작).
RETENTION_DAYS = 90
MAX_ROWS = 20000  # 한 번에 집계할 최대 행 수
MAX_EVENTS = 500  # 화면에 내려보낼 최대 로그 수

SESSION_DAYS = 7
MAX_LOGIN_FAILURES = 5
LOGIN_WINDOW_SEC = 10 * 60

bp = Blueprint("monitor", __name__)

_failures = {}  # 클라이언트 키 -> 최근 로그인 실패 시각 목록
_failures_lock = threading.Lock()


def is_bot(user_agent):
    # UA가 아예 없는 요청도 사람이 브라우저로 들어온 경우는 아니다.
    return not user_agent or bool(_BOT_RE.search(user_agent))


def cookie_visitor():
    """요청에 실린 방문자 ID. 없거나 우리가 발급한 형식이 아니면 None."""
    visitor = request.cookies.get(VISITOR_COOKIE, "")
    return visitor if _VISITOR_RE.match(visitor) else None


def _from_local_proxy():
    # 운영에서는 같은 서버의 cloudflared만 이 앱에 접속한다. 직접 들어온 외부 요청의
    # CF-* / X-Forwarded-* 헤더는 누구나 지어낼 수 있으므로 믿지 않는다.
    try:
        return ipaddress.ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


def client_ip():
    forwarded = request.headers.get("CF-Connecting-IP", "").strip()
    if forwarded and _from_local_proxy():
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return request.remote_addr or ""


# ---------- 기록 ----------


def _log(kind, visitor, query=None, status=None):
    # 로그는 부가 기능이다. 실패해도 본래 응답은 나가야 한다.
    try:
        db.add_access_log(
            ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            kind=kind,
            visitor=visitor,
            ip=client_ip(),
            country=request.headers.get("CF-IPCountry", "")[:2] if _from_local_proxy() else "",
            user_agent=request.headers.get("User-Agent", "")[:300],
            query=query[:200] if query else None,
            status=status,
        )
    except Exception:
        pass


def _log_request(resp):
    """after_request 훅: 페이지 접속과 종목 조회만 남긴다.

    /api/financials는 화면에서 /api/ratios와 항상 같은 종목으로 함께 불리므로
    남기지 않는다(조회 한 번이 두 줄이 되는 것을 막는다).
    """
    if g.get("skip_log"):
        return resp
    if request.endpoint == "index":
        _log("page", g.get("visitor"), status=resp.status_code)
    elif request.endpoint == "api_ratios":
        _log("ratios", cookie_visitor(), request.view_args["ticker"], resp.status_code)
    elif request.endpoint == "api_compare":
        a = request.args
        query = f"{a.get('tickers', '')} ({a.get('from', '')} ~ {a.get('to', '')})"
        _log("compare", cookie_visitor(), query, resp.status_code)
    return resp


@bp.post("/api/hello")
def hello():
    """페이지의 JS가 실행됐다는 신호. HTML만 긁어가는 봇은 이 요청을 보내지 않는다."""
    visitor = cookie_visitor()
    if visitor:
        _log("js", visitor)
    return "", 204


# ---------- 집계 ----------


def summarize(rows):
    """access_log 행들(최신순)을 방문자별로 묶고 사람/봇을 판정한다.

    사람: 봇 UA가 아니고, 우리가 발급한 쿠키를 가진 채 JS를 실행했거나 종목을 조회한 경우.
    쿠키를 보관하지 않는 봇은 접속할 때마다 새 ID를 받으므로, 사람으로 확인되지 않은 행은
    ID 대신 (IP, UA)로 묶는다.
    """
    verified = {
        r["visitor"]
        for r in rows
        if r["visitor"] and r["kind"] != "page" and not is_bot(r["user_agent"])
    }

    groups, events = {}, []
    for r in rows:
        human = r["visitor"] in verified
        key = r["visitor"] if human else (r["ip"], r["user_agent"])
        v = groups.get(key)
        if v is None:
            v = groups[key] = {
                "human": human,
                "me": human and r["visitor"] == cookie_visitor(),
                "ips": [],
                "country": r["country"],
                "user_agent": r["user_agent"],
                "last_seen": r["ts"],
                "pages": 0,
                "searches": 0,
                "queries": [],
            }
        v["first_seen"] = r["ts"]
        if r["ip"] not in v["ips"]:
            v["ips"].append(r["ip"])
        if r["kind"] == "js":
            continue
        if r["kind"] == "page":
            v["pages"] += 1
        else:
            v["searches"] += 1
            if r["query"] not in v["queries"]:
                v["queries"].append(r["query"])
        if len(events) < MAX_EVENTS:
            events.append({
                "ts": r["ts"], "kind": r["kind"], "ip": r["ip"], "query": r["query"],
                "status": r["status"], "human": human, "me": v["me"],
            })

    visitors = list(groups.values())
    return {
        "visitors": visitors,
        "events": events,
        "humans": sum(v["human"] for v in visitors),
        "bots": sum(not v["human"] for v in visitors),
        "searches": sum(v["searches"] for v in visitors if v["human"]),
    }


# ---------- 관리자 API ----------


def _password():
    return os.environ.get("ADMIN_PASSWORD", "")


def is_admin():
    return bool(_password() and session.get("admin"))


def client_key():
    """로그인 실패와 조회 횟수를 세는 단위. IPv6는 한 사람이 /64를 통째로 쓰므로 그 단위로 묶는다."""
    ip = client_ip()
    if ":" in ip:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return ip


def _recent_failures(key, now):
    for k in [k for k, times in _failures.items() if now - times[-1] > LOGIN_WINDOW_SEC]:
        del _failures[k]
    return [t for t in _failures.get(key, []) if now - t <= LOGIN_WINDOW_SEC]


@bp.after_request
def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.post("/api/admin/login")
def login():
    if not _password():
        return jsonify({"error": "서버에 ADMIN_PASSWORD가 설정되지 않았습니다."}), 503
    if (request.content_length or 0) > 4096:
        return jsonify({"error": "요청이 너무 큽니다."}), 413

    body = request.get_json(silent=True)
    given = body.get("password") if isinstance(body, dict) else None
    ok = isinstance(given, str) and hmac.compare_digest(
        given.encode("utf-8", "surrogatepass"), _password().encode("utf-8", "surrogatepass")
    )

    key, now = client_key(), time.monotonic()
    with _failures_lock:
        failures = _recent_failures(key, now)
        if len(failures) >= MAX_LOGIN_FAILURES:
            return jsonify({"error": "로그인 시도가 너무 많습니다. 10분 뒤 다시 시도하세요."}), 429
        if not ok:
            _failures[key] = failures + [now]
            return jsonify({"error": "비밀번호가 올바르지 않습니다."}), 401
        _failures.pop(key, None)

    session.clear()
    session.permanent = True
    session["admin"] = True
    return jsonify({"ok": True})


@bp.post("/api/admin/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


@bp.get("/api/admin/activity")
def activity():
    """최근 days일(KST 자정 기준, 1이면 오늘)의 방문자와 조회 로그."""
    if not is_admin():
        return jsonify({"error": "로그인이 필요합니다."}), 401

    days = min(max(request.args.get("days", 1, type=int), 1), RETENTION_DAYS)
    midnight = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    since = (midnight - timedelta(days=days - 1)).astimezone(timezone.utc)
    rows = db.get_access_log(since.isoformat(timespec="seconds"), MAX_ROWS)
    return jsonify({**summarize(rows), "truncated": len(rows) == MAX_ROWS})


class _SessionInterface(SecureCookieSessionInterface):
    """HTTPS로 들어온 요청에만 Secure를 붙인다(로컬 http 개발에서도 로그인되도록)."""

    def get_cookie_secure(self, app):
        proto = request.headers.get("X-Forwarded-Proto", "") if _from_local_proxy() else ""
        return request.is_secure or proto == "https"


def init_app(app):
    # 서명 키에 비밀번호를 섞어, 비밀번호를 바꾸면 기존 로그인도 모두 풀리게 한다.
    secret = db.get_or_create_kv("session_secret", secrets.token_hex(32))
    app.secret_key = hmac.new(secret.encode(), _password().encode("utf-8", "surrogatepass"), hashlib.sha256).digest()
    app.session_interface = _SessionInterface()
    app.config.update(
        SESSION_COOKIE_NAME="admin_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_DAYS),
    )
    app.register_blueprint(bp)
    app.after_request(_log_request)
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    db.prune_access_log(cutoff.isoformat(timespec="seconds"))
