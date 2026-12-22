"""주가와 재무제표를 함께 써도 되는 종목인지 판정한다.

PER = 주가 x 주식수 / 순이익 같은 지표는 주가와 재무제표의 통화, 그리고 주가와 주식수의 기준이
같아야 맞는다. 해외 상장 종목에는 그렇지 않은 경우가 흔하다.
- 통화: TSM은 주가가 달러, 재무제표가 대만달러다. 런던 상장 종목은 주가가 펜스(GBp)다.
- 주식수: ADR 1주가 원주 여러 주인 경우(BP 1:6, HSBC 1:5)나, 종류주끼리 가치가 다른 경우(BRK-B).
맞지 않으면 틀린 숫자 대신 비워 두고, 여기서 만든 안내 문구를 화면에 보여준다.
"""

# Yahoo가 시가총액 계산에 쓰는 주식수 / 재무상태표 주식수. 자사주 매입 등으로 1에서 조금 벗어나는
# 것은 정상이다(대형주 40여 종목에서 0.90~1.11). ADR·종류주는 0.5 이하이거나 수백 배다.
_SHARES_OK = (0.6, 1.67)

_BLANK = "PER·PBR처럼 주가와 재무제표를 함께 쓰는 지표는 표시하지 않습니다."


def currency_note(price_currency, fin_currency):
    if price_currency and fin_currency and price_currency != fin_currency:
        return f"주가({price_currency})와 재무제표({fin_currency})의 통화가 달라 {_BLANK}"
    return ""


def price_note(info, shares):
    """yfinance info와 최근 재무상태표 주식수로 판정한다. 써도 되면 "", 안 되면 안내 문구."""
    note = currency_note(info.get("currency"), info.get("financialCurrency"))
    if note:
        return note
    implied = info.get("impliedSharesOutstanding") or info.get("sharesOutstanding")
    if implied and shares and not _SHARES_OK[0] <= implied / shares <= _SHARES_OK[1]:
        return f"주가와 재무제표의 주식수 기준이 달라(ADR 또는 종류주) {_BLANK}"
    return ""
