"""
座間市立図書館スクレイパー (CSP 形式の OPAC: /opw/OPW/*.CSP)

OPAC: https://www.library.zama.kanagawa.jp/opw/OPW/OPWSRCH2.CSP?DB=LIB&MODE=1
ログイン: OPWLOGINTIME.CSP?DB=LIB&MODE=1&NEXTPID=OPWUSERINFO
  → ログイン後に利用者情報ページ (OPWUSERINFO.CSP) へ遷移する。

ログイン画面は robots.txt で外部からの取得が禁止されており、実ページを見ずに
実装している。そのため入力欄やテーブルは固定のセレクタではなく、
  - ログイン: パスワード欄 (type=password) と同じフォームのテキスト欄
  - 一覧: 見出し行の語 (「返却」「順位」「書名」など)
で探す。見つからない場合は、個人情報を含まない画面構造 (ページタイトル、
入力欄の name、テーブル見出し、リンク文言) をエラーに出すので、それを見て直す。
"""
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from playwright.async_api import Page, async_playwright

from ..models import LoanItem, ReservationItem

BASE_ZAMA = "https://www.library.zama.kanagawa.jp/opw/OPW/"
LOGIN_URL = BASE_ZAMA + "OPWLOGINTIME.CSP?DB=LIB&MODE=1&NEXTPID=OPWUSERINFO"
USERINFO_URL = BASE_ZAMA + "OPWUSERINFO.CSP?DB=LIB&MODE=1"

JST = timezone(timedelta(hours=9))

# 見出し語
TITLE_KEYS = ("書名", "タイトル", "資料名", "書誌")
AUTHOR_KEYS = ("著者",)
DUE_KEYS = ("返却",)
STATUS_KEYS = ("状態", "状況")
POSITION_KEYS = ("順位",)
UNTIL_KEYS = ("取置期限", "取り置き期限", "取置", "取り置", "期限")
# 「予約確保日」は用意できた日で、取置期限ではない（実測 2026-12: No./状況/順位/タイトル/予約確保日/予約繰下期間/受取館/連絡方法）
READY_ON_KEYS = ("確保日",)
RENEW_KEYS = ("貸出更新",)
NOTE_KEYS = ("備考",)  # 「予約待ちあり」など
PICKUP_KEYS = ("受取",)
# 状態欄の文言のうち表示しないもの（「予約解除可能」は順番待ちの意味だが、受取可能と紛らわしい）
HIDDEN_STATUSES = ("予約解除可能",)
# 「順位」「状態」だけでは「予約の多い資料」ランキング（順位・在架状態の列がある）と区別できないため、
# 利用者自身の予約一覧にしか無い列を必須にする
RESERVATION_MARKERS = ("予約日", "取置", "取り置", "受取", "確保")
# 一覧ではない（ランキング・新着など）ページやリンクを示す語
NOT_MINE_WORDS = ("多い", "ランキング", "ベスト", "新着", "おすすめ", "人気")

# 一覧が空のときの文言（実測 2026-12: 利用者のページに「貸出データはありません。」「予約データはありません。」）
EMPTY_MARKERS = {
    "loan": ("貸出データはありません", "貸出中の資料はありません"),
    "reservation": ("予約データはありません", "予約中の資料はありません"),
}


def _renewable(row: dict[str, str]) -> bool | None:
    """「貸出更新」欄: 延長できない本は「更新できません」、できる本は更新ボタン"""
    text = _pick(row, RENEW_KEYS)
    if not text:
        return None
    return "できません" not in text


def _status(row: dict[str, str]) -> str:
    status = _pick(row, STATUS_KEYS)
    return "" if status in HIDDEN_STATUSES else status


class ZamaLibrary:
    """座間市立図書館スクレイパー (Playwright 使用)"""

    name = "座間市立図書館"

    def __init__(self, card_number: str, password: str) -> None:
        self.card_number = card_number
        self.password = password
        self._playwright = None
        self._browser = None
        self._page: Page | None = None
        self._userinfo_html: str = ""
        self._userinfo_url: str = ""
        self._title_links: dict[str, str] = {}

    async def __aenter__(self) -> "ZamaLibrary":
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=True)
        context = await self._browser.new_context(
            locale="ja-JP",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        self._page = await context.new_page()
        self._page.set_default_timeout(60000)
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    # ---------- ログイン ----------

    async def login(self) -> bool:
        page = self._page
        assert page is not None
        # 利用者ページを開くと、未ログインならログイン認証画面 (OPWUSERCONF.CSP) に切り替わる
        await page.goto(USERINFO_URL)
        await page.wait_for_load_state("networkidle")
        if not _is_login_page(await page.content()):
            await page.goto(LOGIN_URL)
            await page.wait_for_load_state("networkidle")
        print(f"[座間] ログイン画面: {await self._diag()}")

        # 実測 (2026-12): usercardno / userpasswd / Login(submit)。無ければ汎用の探し方
        card = page.locator('input[name="usercardno"]').first
        pw = page.locator('input[name="userpasswd"]').first
        if not await pw.count():
            pw = page.locator('input[type="password"]').first
        if not await pw.count():
            raise RuntimeError("ログイン欄が見つかりません | " + await self._diag())
        if not await card.count():
            marked = await pw.evaluate(
                """(pw) => {
                    const root = pw.form || document;
                    const cands = [...root.querySelectorAll('input')].filter(el => {
                        const t = (el.getAttribute('type') || 'text').toLowerCase();
                        return ['text', 'tel', 'number', 'email', ''].includes(t)
                            && el.offsetParent !== null && !el.disabled && !el.readOnly;
                    });
                    if (!cands.length) return false;
                    cands[0].setAttribute('data-lt-card', '1');
                    return true;
                }"""
            )
            if not marked:
                raise RuntimeError("カード番号欄が見つかりません | " + await self._diag())
            card = page.locator('input[data-lt-card="1"]')

        await card.fill(self.card_number)
        await pw.fill(self.password)

        submit = None
        for sel in (
            'input[name="Login"]',
            'form:has(input[type="password"]) input[type="submit"][value*="ログイン"]',
            'input[type="submit"][value*="ログイン"]',
            'button:has-text("ログイン")',
            'form:has(input[type="password"]) input[type="submit"]',
        ):
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                submit = loc
                break
        try:
            async with page.expect_navigation(timeout=30000):
                if submit is not None:
                    await submit.click()
                else:
                    await pw.press("Enter")
        except Exception:  # noqa: BLE001  (遷移しない場合)
            pass
        await page.wait_for_load_state("networkidle")

        html = await page.content()
        if _is_login_page(html):
            # 認証失敗。アカウントロックを避けるため例外にせず (=リトライさせず) False を返す
            print(f"[座間] ログイン失敗: {_error_text(html)} | {await self._diag()}")
            return False

        # ログイン後の遷移先が利用者ページでなければ「貸出・予約照会」へ
        if "OPWUSERINFO" not in page.url.upper():
            link = page.locator('a:has-text("貸出・予約照会")').first
            if await link.count():
                await link.click()
            else:
                await page.goto(USERINFO_URL)
            await page.wait_for_load_state("networkidle")
        self._userinfo_html = await page.content()
        self._userinfo_url = page.url
        print(f"[座間] ログイン後: {_diag_soup(BeautifulSoup(self._userinfo_html, 'html.parser'), page.url)}")
        if _is_login_page(self._userinfo_html):
            raise RuntimeError("ログイン後に利用者ページを開けません | " + _diag_soup(
                BeautifulSoup(self._userinfo_html, "html.parser"), page.url))
        return True

    # ---------- 一覧取得 ----------

    async def get_loans(self) -> list[LoanItem]:
        rows = await self._collect("loan", ("貸出一覧", "貸出状況", "貸出中", "借りている"))
        items: list[LoanItem] = []
        for r in rows:
            title, author = _title_author(r)
            if not title:
                continue
            items.append(LoanItem(
                title=title,
                author=author,
                due_date=_parse_date(_pick(r, DUE_KEYS)),
                is_renewable=_renewable(r),
                has_reservation="予約" in _pick(r, NOTE_KEYS) or None,
            ))
        return items

    async def get_reservations(self) -> list[ReservationItem]:
        rows = await self._collect("reservation", ("予約一覧", "予約状況", "予約中", "予約している"))
        items: list[ReservationItem] = []
        for r in rows:
            title, author = _title_author(r)
            if not title:
                continue
            pos_text = _pick(r, POSITION_KEYS)
            m = re.search(r"\d+", pos_text.translate(_ZEN2HAN))
            items.append(ReservationItem(
                title=title,
                author=author,
                status=_status(r),
                position=int(m.group()) if m else None,
                available_until=_parse_date(_pick(r, UNTIL_KEYS, exclude=("予約日", "確保日", "繰下"))),
                ready_on=_parse_date(_pick(r, READY_ON_KEYS)),
                pickup_location=_pick(r, PICKUP_KEYS),
            ))
        return items

    async def _collect(self, kind: str, link_words: tuple[str, ...]) -> list[dict[str, str]]:
        """利用者情報ページ → (無ければ) 一覧ページへのリンク先 の順で、該当テーブルの行を集める。"""
        page = self._page
        assert page is not None

        soup = BeautifulSoup(self._userinfo_html, "html.parser")
        tables = _find_tables(soup, kind)
        if tables:
            self._remember_title_links(soup, self._userinfo_url)
            return [row for t in tables for row in t]

        if _looks_empty(soup, kind):
            return []

        link = _find_link(soup, link_words, kind)
        if link:
            href, text = link
            if href.startswith("javascript:"):
                # 「貸出一覧へN」などは javascript: リンクなので、利用者のページでクリックして開く
                if page.url != self._userinfo_url:
                    await page.goto(self._userinfo_url)
                    await page.wait_for_load_state("networkidle")
                try:
                    async with page.expect_navigation(timeout=30000):
                        await page.get_by_text(text, exact=True).first.click()
                except Exception:  # noqa: BLE001
                    pass
            else:
                await page.goto(urljoin(self._userinfo_url, href))
            await page.wait_for_load_state("networkidle")
            html = await page.content()
            soup2 = BeautifulSoup(html, "html.parser")
            print(f"[座間] {_KIND_JA[kind]}一覧ページ: {_diag_soup(soup2, page.url)}")
            tables = _find_tables(soup2, kind)
            if tables:
                self._remember_title_links(soup2, page.url)
                return [row for t in tables for row in t]
            if _looks_empty(soup2, kind):
                return []
            summary = _summary_rows(soup, kind)
            if summary:
                print(f"[座間] {_KIND_JA[kind]}一覧ページを読み取れないため、利用者のページの表を使います（期限なし）")
                return summary
            raise RuntimeError(f"{_KIND_JA[kind]}一覧を読み取れません | " + _diag_soup(soup2, page.url))

        if _looks_empty(soup, kind):
            return []
        summary = _summary_rows(soup, kind)
        if summary:
            print(f"[座間] {_KIND_JA[kind]}一覧へのリンクがないため、利用者のページの表を使います（期限なし）")
            return summary
        raise RuntimeError(
            f"{_KIND_JA[kind]}一覧が見つかりません | " + _diag_soup(soup, self._userinfo_url)
        )

    def _remember_title_links(self, soup: BeautifulSoup, base_url: str) -> None:
        """一覧の書名リンク（書誌詳細 OPWSRCHTYPE.CSP）を {書名: 絶対URL} で覚えておく。"""
        for a in soup.find_all("a", href=re.compile(r"OPWSRCHTYPE\.CSP")):
            self._title_links.setdefault(a.get_text(strip=True), urljoin(base_url, a["href"]))

    async def enrich_authors(self, loans: list, reservations: list) -> None:
        """書名リンクの書誌詳細ページから著者名を補完する。"""
        page = self._page
        assert page is not None
        for item in (*loans, *reservations):
            if item.author:
                continue
            url = self._title_links.get(item.title) or next(
                (u for t, u in self._title_links.items() if t.startswith(item.title)), "")
            if not url:
                continue
            try:
                await page.goto(url)
                await page.wait_for_load_state("networkidle")
                item.author = _parse_author_from_detail(BeautifulSoup(await page.content(), "html.parser"))
            except Exception:  # noqa: BLE001
                pass

    async def logout(self) -> None:
        if self._page:
            try:
                await self._page.click("text=ログアウト", timeout=5000)
            except Exception:  # noqa: BLE001
                pass

    async def _diag(self) -> str:
        page = self._page
        assert page is not None
        return _diag_soup(BeautifulSoup(await page.content(), "html.parser"), page.url)


_KIND_JA = {"loan": "貸出", "reservation": "予約"}
_ZEN2HAN = str.maketrans("０１２３４５６７８９／．－", "0123456789/.-")


# ---------- テーブル解析 ----------

def _cells(tr: Tag) -> list[str]:
    return [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"], recursive=False)]


def _find_tables(soup: BeautifulSoup, kind: str) -> list[list[dict[str, str]]]:
    """見出し語でテーブルを判定し、各行を {見出し: 値} の辞書のリストにして返す。"""
    found: list[list[dict[str, str]]] = []
    for table in soup.find_all("table"):
        if table.find("table"):  # レイアウト用の入れ子テーブルは除外
            continue
        trs = table.find_all("tr")
        if len(trs) < 2:
            continue
        # 見出し行: th を含む最初の行。無ければ1行目
        head_idx = next((i for i, tr in enumerate(trs) if tr.find("th", recursive=False)), 0)
        headers = _cells(trs[head_idx])
        if not headers or any(len(h) > 20 for h in headers):
            continue
        joined = " ".join(headers)
        if not any(k in joined for k in TITLE_KEYS):
            continue
        is_loan = any(k in joined for k in DUE_KEYS)
        is_resv = not is_loan and any(k in joined for k in RESERVATION_MARKERS)
        if (kind == "loan" and not is_loan) or (kind == "reservation" and not is_resv):
            continue
        if _near_not_mine(table):
            continue
        rows: list[dict[str, str]] = []
        for tr in trs[head_idx + 1:]:
            vals = _cells(tr)
            if len(vals) < 2:
                continue
            # 先頭が行番号の th などで1列ずれている場合は右寄せでそろえる
            if len(vals) == len(headers) - 1:
                vals = [""] + vals
            rows.append({h: (vals[i] if i < len(vals) else "") for i, h in enumerate(headers)})
        found.append(rows)
    return found


def _pick(row: dict[str, str], keys: tuple[str, ...], exclude: tuple[str, ...] = ()) -> str:
    for h, v in row.items():
        if any(k in h for k in keys) and not any(x in h for x in exclude):
            return v
    return ""


def _parse_author_from_detail(soup: BeautifulSoup) -> str:
    """書誌詳細の <th>著者</th><td>マイケル・ロング／著 ﾛﾝｸﾞ,ﾏｲｹﾙ ...</td> → 'マイケル・ロング'"""
    for th in soup.find_all("th"):
        if th.get_text(strip=True) == "著者":
            td = th.find_next_sibling("td")
            if td:
                return td.get_text(" ", strip=True).split("／")[0].strip().replace("\u3000", " ")
    return ""


def _title_author(row: dict[str, str]) -> tuple[str, str]:
    title = _pick(row, TITLE_KEYS).strip()
    author = _pick(row, AUTHOR_KEYS).strip()
    if title and not author:
        # 「書名 ／ 著者」形式を分割
        parts = re.split(r"\s*[／/]\s*", title, maxsplit=1)
        if len(parts) == 2 and parts[1]:
            title, author = parts[0], parts[1]
    return title, author


def _summary_rows(soup: BeautifulSoup, kind: str) -> list[dict[str, str]]:
    """利用者のページにある期限なしの貸出表（No./貸出更新/タイトル/区分/バーコード番号/備考/更新回数）。"""
    if kind != "loan":
        return []
    for table in soup.find_all("table"):
        if table.find("table"):
            continue
        trs = table.find_all("tr")
        if len(trs) < 2:
            continue
        headers = _cells(trs[0])
        joined = " ".join(headers)
        if any(k in joined for k in TITLE_KEYS) and ("貸出更新" in joined or "バーコード" in joined):
            rows = []
            for tr in trs[1:]:
                vals = _cells(tr)
                if len(vals) >= 2:
                    rows.append({h: (vals[i] if i < len(vals) else "") for i, h in enumerate(headers)})
            return rows
    return []


def _find_link(soup: BeautifulSoup, words: tuple[str, ...], kind: str) -> tuple[str, str] | None:
    """一覧ページへのリンクを (href, 文言) で返す。javascript: リンクも返す（呼び出し側でクリック）。"""
    ng = ("履歴", "かご", "ログ", "延長", "取消", "照会", "候補") if kind == "loan" \
        else ("履歴", "かご", "ログ", "取消", "方法", "照会", "候補")
    for word in words:  # 具体的な語から順に探す
        for a in soup.find_all("a", href=True):
            text = a.get_text(strip=True)
            if (word in text and len(text) <= 20 and not any(x in text for x in ng)
                    and not any(x in text for x in NOT_MINE_WORDS)
                    and "BEST" not in a["href"].upper() and "NEWBOOK" not in a["href"].upper()):
                href = a["href"]
                if href.startswith("#"):
                    continue
                return href, text
    return None


def _near_not_mine(table: Tag) -> bool:
    """テーブルの見出し（caption・直前の見出し要素）がランキングなどを示すか。"""
    texts = []
    if table.caption:
        texts.append(table.caption.get_text(strip=True))
    prev = table.find_previous(["h1", "h2", "h3", "h4", "h5", "caption", "legend"])
    # 見出しとこの表の間に別の表があれば、その見出しはこの表のものではない
    if prev and prev.find_next("table") is table:
        texts.append(prev.get_text(strip=True))
    return any(w in t for t in texts for w in NOT_MINE_WORDS)


def _is_login_page(html: str) -> bool:
    """ログイン認証画面（未ログイン）かどうか。「ログアウトしています」の文言にも注意。"""
    return ('name="userpasswd"' in html or 'type="password"' in html
            or "ログアウトしています" in html)


def _looks_empty(soup: BeautifulSoup, kind: str) -> bool:
    if _is_login_page(str(soup)):
        return False
    text = soup.get_text(" ", strip=True)
    return any(m in text for m in EMPTY_MARKERS[kind])


# ---------- 日付 ----------

_REIWA_BASE = 2018


def _parse_date(text: str) -> date | None:
    if not text:
        return None
    t = text.translate(_ZEN2HAN)
    m = re.search(r"(20\d{2})\s*[/\-.年]\s*(\d{1,2})\s*[/\-.月]\s*(\d{1,2})", t)
    if m:
        return _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(?:R|令和)\s*(\d{1,2})\s*[/\-.年]\s*(\d{1,2})\s*[/\-.月]\s*(\d{1,2})", t)
    if m:
        return _safe_date(_REIWA_BASE + int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(?<!\d)(\d{1,2})\s*[/月]\s*(\d{1,2})(?!\d)", t)
    if m:  # 年なし: 今日から見て近い方の年
        today = datetime.now(JST).date()
        d = _safe_date(today.year, int(m.group(1)), int(m.group(2)))
        if d and (d - today).days < -180:
            d = _safe_date(today.year + 1, d.month, d.day)
        elif d and (d - today).days > 180:
            d = _safe_date(today.year - 1, d.month, d.day)
        return d
    return None


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


# ---------- 診断用 (個人情報を含めない) ----------

def _error_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for el in soup.find_all(string=re.compile(r"誤|違|正しく|エラー|できません|無効|ロック")):
        s = el.strip()
        if 0 < len(s) <= 80:
            return s
    return "(メッセージなし)"


def _diag_soup(soup: BeautifulSoup, url: str) -> str:
    title = soup.title.get_text(strip=True) if soup.title else ""
    path = urlsplit(url).path.rsplit("/", 1)[-1]
    inputs = [
        f"{i.get('name', '')}:{i.get('type', 'text')}"
        for i in soup.find_all("input")
        if i.get("type", "text") not in ("hidden",)
    ][:12]
    headers = []
    for table in soup.find_all("table"):
        if table.find("table"):
            continue
        tr = table.find("tr")
        if tr:
            h = [c for c in _cells(tr) if len(c) <= 12]
            if h:
                headers.append("/".join(h[:10]))
    links = sorted({
        a.get_text(strip=True) for a in soup.find_all("a")
        if re.search(r"貸出|予約|利用|ログ|一覧", a.get_text(strip=True))
        and len(a.get_text(strip=True)) <= 15
    })[:15]
    s = f"page={path} title={title} inputs={inputs} tables={headers[:8]} links={links}"
    return s[:900]
