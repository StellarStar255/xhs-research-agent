"""Read public X posts through a separate, locally signed-in Chrome profile."""
import json
import os
import subprocess
import sys
import re
import time
from contextlib import contextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import paths, scraper, settings
from .persistence import atomic_json, file_lock, read_json

HOME = "https://x.com"
HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
STATUS_PATH = re.compile(r"/(?:[A-Za-z0-9_]{1,15}|i/web)/status/([0-9]{1,20})(?:/(?:photo|video)/[0-9]+)?/?")
ACCOUNT = '[data-testid="SideNav_AccountSwitcher_Button"]'
LOGIN_FORM = ('input[autocomplete~="username"]', 'input[type="password"]')
POSTS = 'article[data-testid="tweet"]'
EMPTY = '[data-testid="emptyState"]'
PAGE_TIMEOUT = 20000
LOGIN_REQUIRED = "X_LOGIN_REQUIRED: 请点「登录 X」，在 Chrome 登录后再问一次。"
LIMITED = "X_LIMITED: X 暂时限制访问，请稍后再试。"
FALLBACK_COOLDOWN = 300
NO_RESULTS = re.compile(r"^(?:No results for\b|未找到(?:任何)?(?:相关)?结果|没有找到(?:任何)?(?:相关)?结果|沒有(?:找到)?(?:任何)?(?:相關)?結果)", re.I)
UNAVAILABLE = re.compile(r"^(?:This (?:post|tweet) (?:is unavailable|was deleted|doesn.t exist)|"
                         r"(?:这条|此)(?:帖子|推文)(?:不可用|不存在|已删除))", re.I)


class BrowseError(RuntimeError):
    pass


def login_info():
    try:
        value = read_json(paths.DATA_DIR / "twitter-login.json")
    except (OSError, ValueError):
        return None, ""
    if isinstance(value, dict) and value.get("state") == "done":
        name = value.get("nickname")
        return "done", name if isinstance(name, str) else ""
    # Older releases stored just the state string.
    return (value if value in ("done", "expired") else None), ""


def login_state():
    return login_info()[0]


def _save_login_state(state, nickname=""):
    if login_info() != (state, nickname):
        value = {"state": state, "nickname": nickname} if nickname else state
        atomic_json(paths.DATA_DIR / "twitter-login.json", value)


def _remember_account(account):
    try:
        label = account.inner_text(timeout=800)
    except scraper.PlaywrightError:
        label = ""
    name = next((line.strip() for line in label.splitlines() if line.strip()), "")
    _save_login_state("done", name[:80])


def _cooldown_until():
    try:
        value = max(0, int(read_json(paths.DATA_DIR / "twitter-cooldown.json")))
        datetime.fromtimestamp(value)
        return value
    except (OSError, ValueError, TypeError, OverflowError):
        return 0


def _check_cooldown():
    until = cooldown_until()
    if until:
        resume = datetime.fromtimestamp(until).strftime("%Y-%m-%d %H:%M:%S")
        raise BrowseError(f"X_LIMITED: X 暂停访问，{resume} 后可重试。")


def cooldown_until():
    until = _cooldown_until()
    return until if until > time.time() else 0


def _record_limit(response):
    retry_after = response.headers.get("retry-after", "").strip()
    now = time.time()
    try:
        if retry_after.isascii() and retry_after.isdecimal():
            until = now + int(retry_after)
        else:
            retry_date = parsedate_to_datetime(retry_after)
            if retry_date.tzinfo is None:
                raise ValueError("Retry-After date requires a timezone")
            until = retry_date.timestamp()
        datetime.fromtimestamp(until)
    except (ValueError, TypeError, OSError, OverflowError):
        until = now + FALLBACK_COOLDOWN
    until = max(int(now) + 1, int(until + 0.999), _cooldown_until())
    atomic_json(paths.DATA_DIR / "twitter-cooldown.json", until)


def post_url(value):
    """Accept a status link and discard its query, fragment and legacy hostname."""
    try:
        url = urlsplit(value)
        match = STATUS_PATH.fullmatch(url.path)
        if (url.scheme in ("https", "http") and url.hostname in HOSTS
                and url.username is None and url.port is None and match):
            return HOME + url.path[:match.end(1)], match[1]
    except ValueError:
        pass
    raise BrowseError("请提供 x.com 或 twitter.com 的原帖链接。")


def manual_chrome():
    if sys.platform != "darwin" or os.getenv("XHS_BROWSER_CHANNEL", "chrome") != "chrome":
        return None
    for base in (Path("/Applications"), Path.home() / "Applications"):
        executable = base / "Google Chrome.app/Contents/MacOS/Google Chrome"
        if executable.is_file():
            return executable
    return None


def _manual_login(executable, profile, timeout_s):
    profile.mkdir(mode=0o700, exist_ok=True)
    # Chrome itself handles stale locks left after a crash.
    try:
        pid = int(str((profile / "SingletonLock").readlink()).rsplit("-", 1)[-1])
        if pid > 0:
            os.kill(pid, 0)
            raise BrowseError("请先在 X 专用 Chrome 窗口按 ⌘Q 退出，再点「登录 X」。")
    except (OSError, ValueError, OverflowError):
        pass
    proc = subprocess.Popen([str(executable), f"--user-data-dir={profile}", "--no-first-run",
                             "--no-default-browser-check", HOME + "/"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise BrowseError("登录等待超时。请在 X 专用窗口按 ⌘Q 退出后重试。") from exc
    if code:
        raise BrowseError("X 专用 Chrome 未正常退出，请重试。")


@contextmanager
def browser(wait_s=30, *, interactive=False, manual=None, timeout_s=300):
    root = paths.DATA_DIR
    root.mkdir(parents=True, exist_ok=True)
    with file_lock(root / "twitter-browser.guard", timeout=wait_s):
        _check_cooldown()
        headless = not interactive and settings.load()["browser_window"] == "background"
        # Never reopen an existing Playwright profile with a different keychain.
        native = root / "twitter-chrome"
        if manual:
            _manual_login(manual, native, timeout_s)
        options = {"profile_dir": root / "twitter-profile"}
        if sys.platform == "darwin" and native.is_dir():
            options = {"profile_dir": native, "system_keychain": True}
        with scraper._browser_context(headless=headless, **options) as ctx:
            yield ctx.pages[0] if ctx.pages else ctx.new_page()


def _open(page, url, post=False):
    response = None

    def navigation_response(candidate):
        nonlocal response
        if candidate.request.is_navigation_request() and candidate.frame == page.main_frame:
            response = candidate

    page.on("response", navigation_response)
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT) or response
    except scraper.PlaywrightError:
        if response is None or response.status < 400:
            raise
    finally:
        page.remove_listener("response", navigation_response)
    status = response.status if response else None
    if status == 429:
        _record_limit(response)
        _check_cooldown()
        raise BrowseError(LIMITED)
    if status == 403 and settings.load()["browser_window"] == "background" and (post or "/search?" in url):
        raise BrowseError("X 拒绝了后台访问（HTTP 403）。可在设置中选择「显示浏览器窗口」后重试。")
    if post and status in (404, 410):
        raise BrowseError("找不到这篇 X 帖子，可能已删除或无法访问。")
    if status is not None and status >= 400:
        raise BrowseError(f"X 网页无法打开（HTTP {status}）。")


def login(timeout_s=300):
    """Let the user enter credentials and complete any checks on x.com."""
    manual = manual_chrome() if login_state() != "done" else None
    with browser(wait_s=0, interactive=True, manual=manual, timeout_s=timeout_s) as page:
        try:
            _open(page, HOME + "/home")
            account = page.locator(ACCOUNT + ":visible").first
            try:
                account.wait_for(timeout=15000 if manual else 3000)
                _remember_account(account)
                return
            except scraper.PlaywrightTimeout:
                pass
            if manual or (paths.DATA_DIR / "twitter-chrome").is_dir():
                _save_login_state("expired")
                raise BrowseError("未确认 X 登录。请在专用 Chrome 登录，看到首页后按 ⌘Q 退出。")
            if not _login_required(page):
                _open(page, HOME + "/i/flow/login")
            try:
                account.wait_for(timeout=timeout_s * 1000)
                _remember_account(account)
            except scraper.PlaywrightTimeout as exc:
                raise BrowseError("X 登录超时，请再试一次。") from exc
        except scraper.PlaywrightError as exc:
            if page.is_closed():
                raise BrowseError("X 登录窗口已关闭，请点「登录 X」重试。") from exc
            raise


def _login_required(page):
    path = urlsplit(page.url).path
    return (path in ("/login", "/account/access")
            or path.startswith(("/i/flow/login", "/i/jf/onboarding/"))
            or any(page.locator(selector + ":visible").first.is_visible() for selector in LOGIN_FORM))


def _ready(page, target, limited, search=False):
    ready = target.and_(page.locator(":visible")).first
    empty = page.locator(EMPTY + ":visible")
    terminal = (empty.get_by_text(NO_RESULTS) if search else
                page.locator(f'{EMPTY}, [data-testid="tweetUnavailable"], [data-testid="primaryColumn"]')
                .get_by_text(UNAVAILABLE))
    deadline = time.monotonic() + PAGE_TIMEOUT / 1000
    while True:
        if limited():
            _check_cooldown()
            raise BrowseError(LIMITED)
        if _login_required(page):
            _save_login_state("expired")
            raise BrowseError(LOGIN_REQUIRED)
        found = ready.is_visible()
        if found or terminal.first.is_visible():
            account = page.locator(ACCOUNT + ":visible").first
            if account.is_visible():
                _remember_account(account)
            return found
        if time.monotonic() >= deadline:
            raise BrowseError("X 网页未能加载帖子，请在 Chrome 中确认页面可以打开。")
        page.wait_for_timeout(200)


@contextmanager
def _post_page(operation):
    with browser() as page:
        limited = False

        def on_response(response):
            nonlocal limited
            if response.status == 429:
                url = urlsplit(response.url)
                if (url.hostname in HOSTS | {"api.x.com", "api.twitter.com"}
                        and "/graphql/" in url.path and url.path.endswith("/" + operation)):
                    _record_limit(response)
                    limited = True

        page.on("response", on_response)
        try:
            yield page, lambda: limited
        finally:
            page.remove_listener("response", on_response)


def _cards(articles, limit):
    rows = articles.evaluate_all("""articles => articles.map(article => {
        const time = article.querySelector('time');
        const link = time?.closest('a[href]');
        if (article.querySelector('[data-testid="icon-lock"], [data-testid="icon-verified-protected"]')) {
            return null;
        }
        return {
            url: link?.href || '',
            date: time?.getAttribute('datetime') || '',
            author: article.querySelector('[data-testid="User-Name"]')?.innerText || '',
            text: article.querySelector('[data-testid="tweetText"]')?.innerText || ''
        };
    })""")
    seen, results = set(), []
    for row in rows:
        if row is None:
            continue
        try:
            canonical, post_id = post_url(row["url"])
        except BrowseError:
            continue
        if post_id in seen:
            continue
        seen.add(post_id)
        # Keep 12 results, including headers and URLs, within the tool's 60k output window.
        results.append({**row, "url": canonical, "text": row["text"][:4000],
                        "author": row["author"][:300], "date": row["date"][:64]})
        if len(results) == limit:
            break
    return results


def search(keyword):
    with _post_page("SearchTimeline") as (page, limited):
        _open(page, HOME + "/search?q=" + quote(keyword, safe="") + "&src=typed_query")
        articles = page.locator(POSTS)
        if not _ready(page, articles, limited, search=True):
            return []
        results = _cards(articles, 12)
        if not results:
            raise BrowseError("X 网页没有返回可识别的帖子，请稍后再试。")
        return results


def read(value):
    url, post_id = post_url(value)
    with _post_page("TweetDetail") as (page, limited):
        _open(page, url, post=True)
        # A thread can include parent posts, quotes, and replies. Match the
        # timestamp's own status link before returning the requested post.
        timestamp = page.locator(
            f"xpath=(.//time)[1]/ancestor::a[1][contains(concat(@href, '?'), '/status/{post_id}?')"
            f" or contains(concat(@href, '?'), '/status/{post_id}/?')]")
        articles = page.locator(POSTS).filter(has=timestamp)
        results = _cards(articles, 12) if _ready(page, articles, limited) else []
        for row in results:
            if post_url(row["url"])[1] == post_id:
                return [row]
        raise BrowseError("找不到这篇 X 帖子，可能已删除或无法访问。")


def digest(rows):
    header = f"X 帖子数: {len(rows)}\n"
    result = json.dumps(rows, ensure_ascii=False)
    if len(result) > 59000:
        result = json.dumps([{**row, "text": row["text"][:600], "author": row["author"][:150]}
                             for row in rows], ensure_ascii=False)
    return header + result
