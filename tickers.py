"""사용자 입력(한글 종목명 / 6자리 코드(영문 포함 가능) / 영문 티커)을 yfinance 티커로 변환.

- KRX 상장 목록(코드·한글명·시장구분)은 FinanceDataReader로 받아 SQLite(db.stock_map)에 캐시한다.
  주식 목록(StockListing("KRX"))에는 ETF가 없으므로 ETF 목록(StockListing("ETF/KR"))도 함께 받는다.
- 목록은 LISTING_TTL 동안 유효한 것으로 보고, 그 안에는 네트워크 호출을 하지 않는다.
- yfinance 티커 접미사: 코스피/ETF=.KS, 코스닥/코스닥글로벌/코넥스=.KQ
- '이름.KS'/'이름.KQ'로 입력하면 영문 이름이어도 한국 상장 목록에서 찾는다(예: NC.KS -> NC(엔씨소프트) 036570.KS)
"""

import re
from datetime import datetime, timedelta, timezone

import db
import upstream

LISTING_TTL = timedelta(days=7)
# 목록 구성(받아오는 소스)이 바뀌면 1 증가 -> TTL과 무관하게 다음 조회 때 다시 받는다.
LISTING_VERSION = "2"

_HANGUL_RE = re.compile(r"[가-힣]")
_CODE_RE = re.compile(r"^\d[0-9A-Z]{5}$", re.I)  # 0105E0(ETF), 37550K(우선주)처럼 영문이 섞인 코드도 있다

# FinanceDataReader의 Market 값 -> yfinance 접미사
MARKET_SUFFIX = {
    "KOSPI": ".KS",
    "KOSDAQ": ".KQ",
    "KOSDAQ GLOBAL": ".KQ",
    "KONEX": ".KQ",
    "ETF": ".KS",  # 국내 ETF는 모두 유가증권시장 상장
}


def _now():
    return datetime.now(timezone.utc)


def _normalize(name):
    """공백 제거 + 소문자화(영문 혼용 대비). 한글은 그대로."""
    return re.sub(r"\s+", "", name or "").lower()


def has_hangul(s):
    return bool(_HANGUL_RE.search(s or ""))


def _suffix(market):
    return MARKET_SUFFIX.get(market, ".KS")


def to_yf_ticker(code, market):
    return f"{str(code).zfill(6)}{_suffix(market)}"


def _parse_ts(s):
    return datetime.fromisoformat(s) if s else None


def ensure_listing(force=False):
    """KRX 상장 목록 캐시를 확보한다. TTL이 유효하면 아무것도 하지 않는다."""
    last = _parse_ts(db.get_kv("stock_map_fetched_at"))
    fresh = (
        last is not None
        and (_now() - last) <= LISTING_TTL
        and db.get_kv("stock_map_version") == LISTING_VERSION
    )
    if not force and fresh and db.stock_map_count() > 0:
        return

    try:
        import FinanceDataReader as fdr  # 지연 import: 한글 조회가 처음 필요할 때만 로드
        listing = fdr.StockListing("KRX")
    except Exception:
        # 네트워크/라이브러리 문제 -> 기존 캐시가 있으면 그대로 쓰고, 없으면 에러
        if db.stock_map_count() > 0:
            return
        raise

    rows = []
    for code, name, market in zip(listing["Code"], listing["Name"], listing["Market"]):
        if not code or not name or market not in MARKET_SUFFIX:
            continue
        rows.append((str(code).zfill(6), str(name), str(market), _normalize(str(name))))

    # ETF 목록은 실패해도 주식 목록만으로 진행한다(목록에 없는 코드는 resolve의 접미사 추정이 받는다).
    try:
        etfs = fdr.StockListing("ETF/KR")
        for code, name in zip(etfs["Symbol"], etfs["Name"]):
            if code and name:
                rows.append((str(code).zfill(6), str(name), "ETF", _normalize(str(name))))
    except Exception:
        pass

    if rows:
        db.replace_stock_map(rows, _now().isoformat())
        db.set_kv("stock_map_version", LISTING_VERSION)


def _guess_suffix(code):
    """목록에 없는 6자리 코드의 접미사를 yfinance 시세로 추정한다. 둘 다 없으면 None.

    Yahoo는 시장이 틀린 접미사(예: 코스닥 종목에 .KS)에도 시세를 주지만 최근 거래일이 빠져 있다.
    그래서 .KS/.KQ를 모두 받아 마지막 거래일이 늦고 행이 많은 쪽을 고른다(동률이면 .KS).
    """
    import yfinance as yf

    best, best_key = None, None
    for suffix in (".KS", ".KQ"):
        ticker = f"{code}{suffix}"
        try:
            with upstream.yahoo(ticker):
                hist = upstream.history(yf.Ticker(ticker), period="1mo")
        except Exception:
            continue
        if hist is None or hist.empty:
            continue
        key = (hist.index[-1], len(hist))
        if best_key is None or key > best_key:
            best, best_key = ticker, key
    return best


_KR_SUFFIX_RE = re.compile(r"^(.+)\.(KS|KQ)$", re.I)


def _resolve_kr_name(name, suffix, query):
    """KRX 상장 목록에서 이름으로 찾는다. 같은 이름이 양쪽 시장에 있으면 접미사가 가리키는 시장을
    우선하고, 접미사와 실제 시장이 다르면(예: 코스피 종목에 .KQ) 실제 시장의 접미사로 바로잡는다."""
    ensure_listing()
    norm = _normalize(name)
    matches = db.find_stock_by_name(norm)
    if not matches:
        candidates = db.search_stock_by_name(norm)
        if not candidates:
            raise ValueError(f"'{query}'에 해당하는 한국 상장 종목을 찾을 수 없습니다.")
        hint = ", ".join(f"{c['name']}({c['code']})" for c in candidates)
        raise ValueError(f"'{query}'와 정확히 일치하는 한국 상장 종목이 없습니다. 혹시: {hint}")
    preferred = [x for x in matches if _suffix(x["market"]) == "." + suffix]
    m = (preferred or matches)[0]
    return to_yf_ticker(m["code"], m["market"]), f"{m['name']} ({m['code']})"


def resolve(query):
    """입력을 (yf_ticker, display) 로 변환.

    - 한글명   : 정확 일치하는 종목의 코드+접미사로 변환. 없으면 후보를 담은 ValueError.
    - 이름.KS / 이름.KQ: 한국 상장 목록에서 이름으로 찾는다(예: NC.KS -> 036570.KS).
                 영문 이름의 한국 종목이 같은 이름의 미국 티커와 겹칠 때 쓴다.
    - 6자리코드: 상장 목록에서 시장을 찾아 접미사를 붙인다.
                 목록에 없으면 .KS/.KQ 중 시세가 있는 쪽으로 추정하고, 둘 다 없으면 그대로.
    - 그 외    : 그대로 대문자화(영문 티커, 이미 .KS/.KQ가 붙은 코드 등).

    display 는 사람이 읽기 좋은 이름(예: "삼성전자 (005930)")이며 없으면 None.
    """
    q = (query or "").strip()
    if not q:
        raise ValueError("티커 또는 종목명을 입력하세요.")

    # 종목명 + 한국 시장 접미사 (예: NC.KS, naver.ks, 삼성전자.KS).
    # 접미사 없이 "NC"만 치면 미국 티커로 가므로, 한국 종목명을 원할 때 이렇게 구분한다.
    m = _KR_SUFFIX_RE.match(q)
    if m and not _CODE_RE.match(m.group(1).strip()):
        return _resolve_kr_name(m.group(1).strip(), m.group(2).upper(), query)

    if has_hangul(q):
        ensure_listing()
        norm = _normalize(q)
        matches = db.find_stock_by_name(norm)
        if not matches:
            candidates = db.search_stock_by_name(norm)
            if not candidates:
                raise ValueError(f"'{query}'에 해당하는 종목을 찾을 수 없습니다.")
            hint = ", ".join(f"{c['name']}({c['code']})" for c in candidates)
            raise ValueError(f"'{query}'와 정확히 일치하는 종목이 없습니다. 혹시: {hint}")
        m = matches[0]
        return to_yf_ticker(m["code"], m["market"]), f"{m['name']} ({m['code']})"

    if _CODE_RE.match(q):
        q = q.upper()
        ensure_listing()
        found = db.find_stock_by_code(q)
        if found:
            return to_yf_ticker(found["code"], found["market"]), f"{found['name']} ({found['code']})"
        return _guess_suffix(q) or q, None

    return q.upper(), None


if __name__ == "__main__":
    import sys

    query = sys.argv[1] if len(sys.argv) > 1 else "삼성전자"
    yf_ticker, display = resolve(query)
    print(f"input   : {query}")
    print(f"ticker  : {yf_ticker}")
    print(f"display : {display}")
