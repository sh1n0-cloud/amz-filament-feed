#!/usr/bin/env python3
"""Amazon.co.jp filament sale pseudo-feed generator.

Fetches search pages for PLA/PETG/TPU/TPE filament, extracts items that are
on sale (>=5% below the displayed reference price, or with a coupon), and
writes an RSS 2.0 feed (feed.xml) next to this script.

Review fixes applied 2026-11-16 (Codex sol review, H1/H2/H3/M4/L1):
- Result elements are located by their full start tag; the ASIN is taken
  from the start tag itself when present, so attribute order in the tag
  cannot shift ASIN/title pairing (H1).
- A fetch/parse failure for any material aborts the run without touching
  the previous feed; a genuinely empty result set publishes an empty
  feed instead (H2/M4).
- The discount threshold uses integer math, no pre-rounding (L1).
"""

import html as htmlmod
import json
import random
import re
import subprocess
import sys
import time
from datetime import datetime
from email.utils import formatdate
from pathlib import Path
from xml.sax.saxutils import escape

REPO = Path(__file__).resolve().parent
FEED = REPO / "feed.xml"
STATE_DIR = Path.home() / ".local" / "state" / "amz-filament-feed"
STATE = STATE_DIR / "state.json"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MATERIALS = {
    "PLA": "PLA フィラメント 1.75mm 1kg",
    "PETG": "PETG フィラメント 1.75mm 1kg",
    "TPU": "TPU フィラメント 1.75mm 1kg",
    "TPE": "TPE フィラメント 1.75mm",
}

RESULT_TAG = re.compile(r'<div[^>]*data-component-type="s-search-result"[^>]*>')
ASIN_RE = re.compile(r'data-asin="([A-Z0-9]{10})"')
PRICE_RE = re.compile(r'class="a-price"[^>]*>\s*<span class="a-offscreen">￥([\d,]+)')
LIST_RE = re.compile(r"過去:?\s*￥([\d,]+)")
TITLE_ARIA_RE = re.compile(r'<h2[^>]*aria-label="([^"]+)"')
TITLE_TEXT_RE = re.compile(r"<h2[^>]*>(?:<a[^>]*>)?\s*(?:<span[^>]*>)?([^<]{8,250})")


class FetchError(Exception):
    # throttled=True: 429/503 等でリトライを使い切った。IP 単位で絞られている
    # 可能性が高く、同じ実行内で残りの素材を叩いても無駄なので呼び出し側が打ち切る。
    def __init__(self, msg, throttled=False):
        super().__init__(msg)
        self.throttled = throttled


# --- 取得の堅牢化（2026-11-29）---------------------------------------------
# 11-27〜28 に3回連続で失敗した（curl rc=22 = HTTP 4xx/5xx、および gzip 応答を
# text=True で読んで UTF-8 decode エラー）。リクエスト量は現行水準（1実行4リク）
# を大きく変えないため、リトライは1リクあたり最大 MAX_ATTEMPTS 回に抑える。
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (5, 20)  # 1回目失敗後 / 2回目失敗後の待ち（+ジッタ）
INTER_REQUEST_SECONDS = 3  # 素材間の間隔。バースト送信を避ける
RETRY_HTTP = {429, 500, 502, 503, 504}
# curl の一時的な通信エラー: 6 名前解決 / 7 接続 / 28 タイムアウト / 35 TLS /
# 52 空応答 / 56 受信失敗
RETRY_CURL_RC = {6, 7, 28, 35, 52, 56}
RESULT_MARKER = 'data-component-type="s-search-result"'
# 検索結果の代わりに返る検証ページ（ボット判定）の目印
BLOCK_MARKERS = (
    "captcha",
    "api-services-support@amazon.com",
    "Robot Check",
    "ロボットではありません",
)
HEADERS = [
    "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language: ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests: 1",
    "Sec-Fetch-Dest: document",
    "Sec-Fetch-Mode: navigate",
    "Sec-Fetch-Site: none",
    "Sec-Fetch-User: ?1",
]
SLEEP = time.sleep  # テストで差し替える


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def _curl_once(url):
    """1回取得して (http_code, body_bytes) を返す。通信失敗は FetchError。

    -f を付けない: 付けると 503 等で本文と状態コードが捨てられ、rc=22 としか
    分からなかった（原因切り分けができない）。ステータスは -w で受ける。
    --compressed: Accept-Encoding を送り、gzip/br 応答を curl に展開させる。
    """
    cmd = ["curl", "-s", "-L", "--compressed", "--max-time", "40", "-A", UA]
    for h in HEADERS:
        cmd += ["-H", h]
    cmd += ["-w", "\n%{http_code}", url]
    r = subprocess.run(cmd, capture_output=True)  # bytes のまま受ける
    if r.returncode != 0:
        err = FetchError(f"curl rc={r.returncode}")
        err.curl_rc = r.returncode
        raise err
    body, _, code = r.stdout.rpartition(b"\n")
    try:
        return int(code), body
    except ValueError:
        raise FetchError(f"unparseable curl status {code[:20]!r}")


def _decode_body(body):
    # --compressed でも展開されなかった gzip（Content-Encoding を伴わない等）への保険
    if body[:2] == b"\x1f\x8b":
        import gzip

        try:
            body = gzip.decompress(body)
        except (OSError, EOFError) as e:
            raise FetchError(f"gzip decompress failed: {e}")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as e:
        raise FetchError(f"not utf-8 text ({e}); head={body[:8].hex()}")


def _validate(text):
    if RESULT_MARKER in text:
        return
    low = text.lower()
    for mk in BLOCK_MARKERS:
        if mk.lower() in low:
            raise FetchError(f"bot-check page returned (marker {mk!r})", throttled=True)
    raise FetchError(
        f"no search results in page ({len(text)} chars; blocked or layout changed)"
    )


def fetch(url):
    last = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            code, body = _curl_once(url)
            if code in RETRY_HTTP:
                last = FetchError(f"HTTP {code}", throttled=code in (429, 503))
            elif code != 200:
                # 404 等はリトライしても変わらない
                raise FetchError(f"HTTP {code}")
            else:
                text = _decode_body(body)
                _validate(text)
                return text
        except FetchError as e:
            # 通信系の一時エラーだけリトライ。内容不正（検証ページ・非UTF-8）は
            # 即時失敗にして、無駄な追加リクエストを送らない。
            if getattr(e, "curl_rc", None) in RETRY_CURL_RC:
                last = e
            else:
                raise
        if attempt < MAX_ATTEMPTS:
            wait = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
            wait += random.uniform(0, 2)
            log(
                f"retry {attempt}/{MAX_ATTEMPTS - 1} after {last}; sleeping {wait:.1f}s"
            )
            SLEEP(wait)
    raise FetchError(
        f"{last} (gave up after {MAX_ATTEMPTS} attempts)",
        throttled=getattr(last, "throttled", False),
    )


def search_url(query):
    from urllib.parse import quote_plus

    return "https://www.amazon.co.jp/s?k=" + quote_plus(query)


def parse(page, material):
    tags = list(RESULT_TAG.finditer(page))
    items = []
    for i, m in enumerate(tags):
        seg = page[m.end() : (tags[i + 1].start() if i + 1 < len(tags) else len(page))]
        cut = seg.find('id="navFooter"')
        if cut > 0:
            seg = seg[:cut]
        tag_asin = ASIN_RE.search(m.group(0))
        if tag_asin:
            asin = tag_asin.group(1)
        else:
            am = ASIN_RE.search(seg)
            if not am:
                continue
            asin = am.group(1)
        tm = TITLE_ARIA_RE.search(seg)
        if tm:
            title = htmlmod.unescape(tm.group(1))
        else:
            tm = TITLE_TEXT_RE.search(seg)
            title = htmlmod.unescape(tm.group(1)).strip() if tm else ""
        title = re.sub(r"^スポンサー広告\s*-\s*", "", title).strip()
        if material.upper() not in title.upper():
            continue
        pm = PRICE_RE.search(seg)
        if not pm:
            continue
        price = int(pm.group(1).replace(",", ""))
        lm = LIST_RE.search(seg)
        listp = int(lm.group(1).replace(",", "")) if lm else None
        coupon = "クーポン" in seg
        pct = 0
        if listp and listp > price:
            pct = round((1 - price / listp) * 100)
        if listp and price * 100 <= listp * 95:
            pass  # at least 5% off: include
        elif coupon:
            pass  # coupon: include
        else:
            continue
        items.append(
            {
                "asin": asin,
                "title": title,
                "price": price,
                "list": listp,
                "pct": pct,
                "coupon": coupon,
                "material": material,
            }
        )
    return items


def load_state():
    # Normalize entries to epoch ints. The first version of this script
    # stored ISO strings; unparseable entries are dropped (sol review M5).
    try:
        raw = json.loads(STATE.read_text())
    except Exception:
        return {}
    state = {}
    if not isinstance(raw, dict):
        return {}
    for asin, ent in raw.items():
        if not isinstance(ent, dict):
            continue
        norm = {}
        for key in ("first_seen", "last_seen"):
            v = ent.get(key)
            if isinstance(v, (int, float)):
                norm[key] = int(v)
            elif isinstance(v, str):
                try:
                    norm[key] = int(datetime.fromisoformat(v).timestamp())
                except ValueError:
                    pass
        if norm:
            state[asin] = norm
    return state


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(STATE)


def build_feed(items, state, now):
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"><channel>',
        "<title>Amazon フィラメント セール（疑似フィード）</title>",
        "<link>https://www.amazon.co.jp/</link>",
        "<description>PLA/PETG/TPU/TPE フィラメントのセール品（割引5%以上またはクーポン付き）を mcp-server から定期取得した疑似フィード</description>",
        f"<lastBuildDate>{formatdate(now)}</lastBuildDate>",
    ]
    for it in items:
        bits = [f"素材: {it['material']}", f"価格: ￥{it['price']:,}"]
        if it["list"]:
            bits.append(f"過去価格: ￥{it['list']:,}（-{it['pct']}%）")
        if it["coupon"]:
            bits.append("クーポンあり")
        label = f"【{it['material']}】{it['title']} — ￥{it['price']:,}"
        if it["pct"]:
            label += f" -{it['pct']}%"
        if it["coupon"]:
            label += " クーポンあり"
        pub = state.get(it["asin"], {}).get("first_seen", now)
        parts.append("<item>")
        parts.append(f"<title>{escape(label)}</title>")
        parts.append(f"<link>https://www.amazon.co.jp/dp/{it['asin']}</link>")
        parts.append(f'<guid isPermaLink="false">{it["asin"]}</guid>')
        parts.append(f"<pubDate>{formatdate(pub)}</pubDate>")
        parts.append(f"<description>{escape(' / '.join(bits))}</description>")
        parts.append("</item>")
    parts.append("</channel></rss>")
    return "\n".join(parts) + "\n"


def main():
    state = load_state()
    found = {}
    failed = []
    for n, (mat, q) in enumerate(MATERIALS.items()):
        if n:
            SLEEP(INTER_REQUEST_SECONDS)
        try:
            page = fetch(search_url(q))
        except Exception as e:
            print(f"ERROR {mat}: {e}", file=sys.stderr)
            failed.append(mat)
            if getattr(e, "throttled", False):
                # 絞られている最中に残りを叩かない（リクエスト量を増やさない）
                skipped = list(MATERIALS)[n + 1 :]
                if skipped:
                    print("throttled; skipping: " + ", ".join(skipped), file=sys.stderr)
                    failed.extend(skipped)
                break
            continue
        for it in parse(page, mat):
            prev = found.get(it["asin"])
            if prev is None or it["pct"] > prev["pct"]:
                found[it["asin"]] = it
    if failed:
        print(
            "failed materials: " + ", ".join(failed) + "; keeping previous feed",
            file=sys.stderr,
        )
        return 1
    items = sorted(found.values(), key=lambda x: -x["pct"])[:30]
    now = int(time.time())
    for it in items:
        ent = state.setdefault(it["asin"], {})
        ent.setdefault("first_seen", now)
        ent["last_seen"] = now
    cutoff = now - 30 * 86400
    state = {
        k: v
        for k, v in state.items()
        if v.get("last_seen", v.get("first_seen", now)) >= cutoff
    }
    save_state(state)
    xml = build_feed(items, state, now)
    tmp = FEED.with_suffix(".tmp")
    tmp.write_text(xml, encoding="utf-8")
    tmp.replace(FEED)
    print(f"feed written: {len(items)} items")
    return 0


if __name__ == "__main__":
    sys.exit(main())
