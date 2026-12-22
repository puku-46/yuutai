"""株価アラート通知(前場引け・後場引けに定時実行する想定)

動作:
  1. スプレッドシートの settings / holdings / watch を読む
  2. 名義ごとに、前日比がしきい値(%)以上の銘柄を抽出(上昇・下落どちらも)
  3. 該当があった名義にだけ、1通にまとめて Make(Webhook) 経由でLINE送信

米国株(BDX など、.T が付かないコード)の扱い:
  ・通知するのは「前場引け」の回だけ(1日1回)。後場引けの通知には入れない。
  ・日本の前場引け(11:30ごろ)の時点では米国市場は閉まっているので、米国株は「前日の米国終値」ベース。
    前日比(%)はドル建て。表示の価格は、その時点のドル円レートで円に換算し、( )内にドル建ての値段を添える。
  ・米国が休場だった翌日などで、データが古い(前回の通知と同じ動きになってしまう)場合は入れない。

使い方:
  python notify.py --dry-run          # 送信せず、内容を画面に表示(まずこれで確認)
  python notify.py --dry-run --force  # 休場日・時間外でも判定する(テスト用)
  python notify.py                    # 本番(LINEへ送信)

環境変数・LINE送信の設定は notify_common.py を参照(MAKE_WEBHOOK_URL / LINE_USER_IDS など)。

必要: pip install gspread yfinance pandas requests
"""
import argparse
import sys
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from notify_common import WEBHOOK_URL, open_spreadsheet, send_line  # スプレッドシート・LINE送信は共通部品

JST = ZoneInfo("Asia/Tokyo")

DEFAULT_MEMBERS = ["やす", "ぼーちゃん", "長男", "ぷく", "その他"]  # common.py の OWNERS と同じ
DEFAULT_THRESHOLD = 3.0
FX_CODE = "USDJPY=X"  # ドル円レート(円換算に使う)
US_SESSION = "前場引け"  # 米国株を通知に入れる回
COLUMNS = {
    "holdings": ["名義", "銘柄コード", "銘柄名", "取得単価", "株数"],
    "watch": ["名義", "銘柄コード", "銘柄名", "目標価格"],
    "settings": ["名義", "しきい値(%)", "通知ON"],
}
NUMERIC_COLUMNS = ["取得単価", "株数", "目標価格", "しきい値(%)"]
KIND_LABEL = {"holdings": "保有", "watch": "注目"}


# ------------------------------------------------------------
# スプレッドシート読み込み
# ------------------------------------------------------------
def read_tab(ss, kind: str) -> pd.DataFrame:
    cols = COLUMNS[kind]
    values = ss.worksheet(kind).get_all_values()

    if len(values) < 2:  # ヘッダーのみ・空のタブ
        if kind == "settings":  # 画面アプリと同じ初期値
            return pd.DataFrame(
                {"名義": DEFAULT_MEMBERS, "しきい値(%)": DEFAULT_THRESHOLD, "通知ON": True}
            )
        return pd.DataFrame(columns=cols)

    header, body = values[0], values[1:]
    missing = [c for c in cols if c not in header]
    if missing:
        raise ValueError(f"「{kind}」タブの1行目に次の列が必要です: {', '.join(missing)}")

    df = pd.DataFrame(body, columns=header)[cols]
    df = df[(df != "").any(axis=1)].reset_index(drop=True)
    for c in ["名義", "銘柄コード", "銘柄名"]:
        if c in df:
            df[c] = df[c].astype(str).str.strip()
    for c in NUMERIC_COLUMNS:
        if c in df:
            half = df[c].astype(str).map(lambda x: unicodedata.normalize("NFKC", x))  # 全角数字も半角に
            df[c] = pd.to_numeric(half.str.replace(",", ""), errors="coerce")
    if "通知ON" in df:
        df["通知ON"] = df["通知ON"].astype(str).str.strip().str.upper().isin(["TRUE", "1", "はい", "ON"])
    return df


# ------------------------------------------------------------
# 株価取得・休場判定
# ------------------------------------------------------------
def fetch_prices(codes) -> dict:
    """銘柄コード -> {'last': 現在値, 'prev': 前日終値, 'date': 最新の足の日付}。取得できない銘柄は含めない。"""
    prices = {}
    for code in sorted(set(codes)):
        try:
            closes = yf.Ticker(code).history(period="5d")["Close"].dropna()
            if len(closes) >= 2:
                prices[code] = {
                    "last": float(closes.iloc[-1]),
                    "prev": float(closes.iloc[-2]),
                    "date": closes.index[-1].date(),
                }
        except Exception as e:  # 1銘柄の失敗で全体を止めない
            print(f"[警告] {code} の株価を取得できませんでした: {e}", file=sys.stderr)
    return prices


def market_is_open_today() -> bool:
    """基準銘柄の最新の足が今日の日付なら、今日は取引があった(休場日ではない)と判断する。"""
    hist = yf.Ticker("7203.T").history(period="5d")
    return (not hist.empty) and hist.index[-1].date() == datetime.now(JST).date()


# ------------------------------------------------------------
# 判定とメッセージ作成(ネットワーク不要の部分)
# ------------------------------------------------------------
def fmt_price(v: float) -> str:
    return f"{v:,.1f}".rstrip("0").rstrip(".")


def currency_of(code: str) -> str:
    """日本株(.T)=円 / .T以外でドットなし=米国株=USD / それ以外は未対応('?')"""
    if code.endswith(".T"):
        return "円"
    if "." not in code:
        return "USD"
    return "?"


def us_data_is_fresh(bar_date, now) -> bool:
    """米国株の最新の足が『直前の米国取引日』のものか。
    火〜金の朝なら前日、月曜の朝なら金曜の足が正常。米国の休場日の翌日などで古いデータなら False。"""
    if bar_date is None:
        return False
    days = (now.date() - bar_date).days
    return 0 <= days <= (3 if now.weekday() == 0 else 1)


def collect_alerts(df: pd.DataFrame, kind: str, threshold: float, prices: dict, now, session: str) -> list:
    alerts = []
    rate = (prices.get(FX_CODE) or {}).get("last")
    for _, r in df.iterrows():
        code = r["銘柄コード"]
        p = prices.get(code)
        if not p or not p["prev"]:
            continue
        cur = currency_of(code)
        if cur == "USD":
            # 米国株: 前場引けの回だけ。為替が取れない・データが古い場合は入れない
            if session != US_SESSION or not rate or not us_data_is_fresh(p.get("date"), now):
                continue
        elif cur != "円":
            continue
        pct = (p["last"] - p["prev"]) / p["prev"] * 100
        if abs(pct) >= threshold:
            alerts.append((kind, r["銘柄名"], code, p["last"], pct, cur))
    return alerts


def format_line(alert: tuple, rate) -> str:
    kind, name, code, last, pct, cur = alert
    if cur == "USD":
        price = f"{fmt_price(last * rate)}円({last:,.2f}ドル)"  # 円換算 + ドル建ての値段
    else:
        price = f"{fmt_price(last)}円"
    return f"【{KIND_LABEL[kind]}】{name}({code.removesuffix('.T')}) {price} {pct:+.1f}%"


def build_messages(session: str, holdings, watch, settings, prices: dict, now=None) -> dict:
    """名義 -> 送信メッセージ。該当銘柄がない名義・通知OFFの名義は含めない。"""
    now = now or datetime.now(JST)
    rate = (prices.get(FX_CODE) or {}).get("last")
    messages = {}
    for _, s in settings[settings["通知ON"]].iterrows():
        owner, threshold = s["名義"], float(s["しきい値(%)"])
        alerts = collect_alerts(holdings[holdings["名義"] == owner], "holdings", threshold, prices, now, session)
        alerts += collect_alerts(watch[watch["名義"] == owner], "watch", threshold, prices, now, session)
        if not alerts:
            continue
        alerts.sort(key=lambda a: abs(a[4]), reverse=True)  # 動きが大きい順
        lines = [f"📈 株価アラート {now:%m/%d} {session}(前日比±{threshold:g}%以上)"]
        lines += [format_line(a, rate) for a in alerts]
        if any(a[5] == "USD" for a in alerts):
            lines.append(f"※米国株は前日の米国終値。前日比はドル建て、円換算は{rate:,.2f}円/ドル")
        messages[owner] = "\n".join(lines)
    return messages


# ------------------------------------------------------------
# メイン
# ------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="送信せず内容を表示する")
    ap.add_argument("--force", action="store_true", help="休場日チェックを行わない")
    ap.add_argument("--session", help="メッセージの見出し(省略時は時刻から自動:前場引け/後場引け)")
    args = ap.parse_args(argv)

    now = datetime.now(JST)
    session = args.session or ("前場引け" if now.hour < 13 else "後場引け")

    if not args.force and not market_is_open_today():
        print("今日は休場日(または株価データなし)のため、通知しません。")
        return 0

    ss = open_spreadsheet()
    settings = read_tab(ss, "settings")
    holdings = read_tab(ss, "holdings")
    watch = read_tab(ss, "watch")

    active = set(settings.loc[settings["通知ON"], "名義"])
    codes = list(holdings.loc[holdings["名義"].isin(active), "銘柄コード"])
    codes += list(watch.loc[watch["名義"].isin(active), "銘柄コード"])
    if session == US_SESSION and any(currency_of(c) == "USD" for c in codes):
        codes.append(FX_CODE)  # 米国株を円換算するためのドル円レート
    prices = fetch_prices(codes)
    if session == US_SESSION and FX_CODE not in prices and any(currency_of(c) == "USD" for c in codes):
        print("[警告] ドル円レートを取得できなかったため、米国株は通知に含めません。", file=sys.stderr)

    messages = build_messages(session, holdings, watch, settings, prices, now)
    if not messages:
        print("しきい値を超えた銘柄はありませんでした。")
        return 0

    failed = 0
    for owner, text in messages.items():
        if args.dry_run or not WEBHOOK_URL:
            print(f"--- {owner} 宛て{'(dry-run)' if args.dry_run else '(MAKE_WEBHOOK_URL未設定のため表示のみ)'} ---\n{text}\n")
            continue
        try:
            send_line(owner, text)
            print(f"{owner} 宛てに送信しました。")
        except Exception as e:
            failed += 1
            print(f"[エラー] {owner} 宛ての送信に失敗: {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
