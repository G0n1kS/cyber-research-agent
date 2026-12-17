"""Public feeds, APIs and a read-only browser for Ollama's catalogue."""

import calendar
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import feedparser
import requests
from bs4 import BeautifulSoup

DAY = 86400
UA = "ResearchDigest/1.0"
X_POST = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/(\w+)/status/(\d+)")
ARXIV = re.compile(r"https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/(\d{4}\.\d+)")
PAPERS = (
    "coding agent", "coding agents", "agent harness", "agent skills", "MCP",
    "model context protocol", "agent security", "prompt injection", "tool calling",
    "agentic RAG", "LLM inference", "LLM quantization", "KV cache", "LLM security",
    "reverse engineering", "binary analysis", "decompilation", "local LLM",
    "retrieval augmented generation", "software engineering agents", "code agents",
)


def clean(text):
    return " ".join((text or "").replace("\u200b", "").split())


def canonical(url):
    if not url or len(url) > 500 or re.search(r'[\s<>"\\\x00-\x1f]', url):
        return ""
    try:
        p = urlsplit(url)
        if (p.scheme not in {"http", "https"} or not p.hostname or p.username
                or p.port or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]+", p.hostname)):
            return ""
    except ValueError:
        return ""
    if m := ARXIV.match(url):
        return "https://arxiv.org/abs/" + m[1]
    if m := X_POST.match(url):
        return f"https://x.com/{m[1]}/status/{m[2]}"
    query = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(
        ("utm_", "mc_", "fbclid", "gclid", "ref_src", "ref_url", "srsltid")
    )]
    return urlunsplit(("https", p.hostname, p.path.rstrip("/"), urlencode(query), ""))


def timestamp(value):
    return int(datetime.fromisoformat(value).timestamp())


@dataclass
class Item:
    source: str
    url: str
    title: str
    text: str
    published: int
    ref: str = ""  # secondary source, when the primary URL is a citation


@dataclass
class Window:
    now: int
    since: int
    etag: str = ""
    modified: str = ""


def get(url, *, params=None, headers=None, window=None, timeout=(6, 18), redirects=True):
    headers = {"User-Agent": UA, **(headers or {})}
    if window and window.etag:
        headers["If-None-Match"] = window.etag
    if window and window.modified:
        headers["If-Modified-Since"] = window.modified
    with requests.get(url, params=params, headers=headers, timeout=timeout,
                      stream=True, allow_redirects=redirects and "Authorization" not in headers) as r:
        if r.status_code == 304 and window:
            return None
        r.raise_for_status()
        if r.status_code != 200:
            raise ValueError("Unexpected HTTP status")
        body = bytearray()
        for chunk in r.iter_content(65536):
            body.extend(chunk)
            if len(body) > 8_000_000:
                raise ValueError("Response too large")
        if window:
            window.etag = r.headers.get("ETag", "")
            window.modified = r.headers.get("Last-Modified", "")
        return bytes(body)


def api(url, **kwargs):
    return json.loads(get(url, **kwargs))


def x_citations(soup, url, published):
    """Public posts cited by publishers. Do not fetch the X web interface."""
    for a in soup.find_all("a", href=X_POST):
        link = X_POST.match(a["href"])
        parent = a.find_parent(["p", "blockquote", "li"]) or a.parent
        quote = clean(parent.get_text(" ", strip=True))
        if len(quote) < 70 or len(quote) > 2600:
            continue
        when = ((int(link[2]) >> 22) + 1288834974657) // 1000
        if when > published + DAY or when < published - 5 * DAY:
            continue
        yield Item("X · " + link[1], link[0], quote[:150],
                   "Контекст цитирования, не дословный пост: " + quote, when, url)


def feed(name, url, win):
    data = get(url, window=win)
    if data is None:
        return
    rss = feedparser.parse(data)
    if not rss.version or (rss.bozo and not rss.entries):
        raise ValueError("Invalid feed")
    for entry in rss.entries:
        date = entry.get("published_parsed") or entry.get("updated_parsed")
        if not date or (when := calendar.timegm(date)) < win.since:
            continue
        link = entry.get("link", "")
        title = clean(entry.get("title"))
        raw = (entry.get("content") or [{}])[0].get("value") or entry.get("summary", "")
        if name.startswith("arXiv"):
            if "Announce Type: replace" in raw:
                continue
            text = raw.split("Abstract: ", 1)[-1]
        else:
            soup = BeautifulSoup(raw, "html.parser")
            text = soup.get_text(" ", strip=True)
            if name in {"Latent Space", "Simon Willison", "Interconnects"}:
                yield from x_citations(soup, link, when)
        if name.startswith("GitHub"):
            title = name.split(" · ")[1] + " " + title
            text = text.split("Website: https://llama.app", 1)[0]
        elif name == "OpenCode":
            title = f"OpenCode {link.rsplit('/', 1)[-1]}: {title}"
        yield Item(name, link, title, text, when)


def arxiv(win):
    # Submission and public announcement dates can be several days apart.
    start = win.since - 4 * DAY
    query = " OR ".join(f'ti:"{term}"' for term in PAPERS)
    params = {"search_query": f"({query})", "sortBy": "submittedDate",
              "sortOrder": "descending", "max_results": 200}
    for page in range(5):
        if page:
            time.sleep(3.2)  # arXiv API requests must be spaced out
        params["start"] = page * 200
        data = feedparser.parse(get("https://export.arxiv.org/api/query", params=params))
        if not data.version or not data.entries or data.entries[0].title == "Error":
            raise ValueError("arXiv API")
        for paper in data.entries:
            when = calendar.timegm(paper.published_parsed)
            if when < start:
                return
            yield Item("arXiv", paper.link, paper.title, paper.summary, when)
        if (page + 1) * 200 >= int(data.feed.get("opensearch_totalresults", 0)):
            return


def daily_papers(win):
    day = datetime.fromtimestamp(win.now, UTC).date()
    since = datetime.fromtimestamp(win.since, UTC).date()
    while day >= since:
        posts = api("https://huggingface.co/api/daily_papers", params={"date": day.isoformat()})
        for record in posts:
            paper = record["paper"]
            if not re.fullmatch(r"\d{4}\.\d+", paper["id"]):
                continue
            when = timestamp(paper.get("submittedOnDailyAt") or record["publishedAt"])
            yield Item("HF Papers", "https://arxiv.org/abs/" + paper["id"], paper["title"],
                       paper["summary"], when, "https://huggingface.co/papers/" + paper["id"])
        day -= timedelta(days=1)


def models(win):
    params = {"filter": "text-generation", "sort": "trendingScore", "direction": -1, "limit": 100}
    for m in api("https://huggingface.co/api/models", params=params):
        when = timestamp(m["createdAt"])
        if m["likes"] < 15 or when < min(win.since, win.now - 7 * DAY):
            continue
        text = f"Карточка модели. Метки: {', '.join(m['tags'][:18])}. Отметок нравится: {m['likes']}."
        yield Item("HF Models", "https://huggingface.co/" + m["id"], m["id"], text, when)


def repositories(win):
    # Revisit the last few days: new projects often gain stars after the first scan.
    since = datetime.fromtimestamp(min(win.since, win.now - 5 * DAY), UTC).date()
    for search in (
        "topic:ai-agents",
        '"MCP" OR "opencode" OR "local LLM" OR "agent harness" OR "RAG" in:name,description',
        '"decompiler" OR "binary analysis" OR "AI security" OR "LLM security" in:name,description',
    ):
        params = {"q": f"{search} created:>={since} archived:false stars:>=20",
                  "sort": "stars", "order": "desc", "per_page": 55}
        for repo in api("https://api.github.com/search/repositories", params=params)["items"]:
            desc = clean(repo.get("description"))
            if repo["fork"] or len(desc) < 35:
                continue
            text = f"{desc} Темы: {', '.join(repo['topics'][:10])}. ★ {repo['stargazers_count']}."
            yield Item("GitHub", repo["html_url"], repo["full_name"], text, timestamp(repo["created_at"]))


def releases(repo, name, win):
    head = list(feed(name, f"https://github.com/{repo}/releases.atom", win))
    yield from head
    # Atom only includes ten releases. Paginate after a longer absence if all
    # ten fit inside the missed window (especially common for llama.cpp).
    if len(head) < 10 or win.now - win.since <= 10 * 3600:
        return
    for page in range(1, 9):
        data = api(f"https://api.github.com/repos/{repo}/releases", params={"page": page, "per_page": 30})
        for release in data:
            if not release.get("published_at"):
                continue
            published = timestamp(release["published_at"])
            if published < win.since:
                return
            # llama.cpp marks all continuously published builds as prereleases.
            if release["prerelease"] and repo != "ggml-org/llama.cpp":
                continue
            title = repo.split("/")[1] + " " + (release["name"] or release["tag_name"])
            notes = (release.get("body") or "").split("Website:", 1)[0]
            yield Item(name, release["html_url"], title, notes, published)
        if len(data) < 30:
            break


def excerpt(row):
    """Enrich short API descriptions only for entries selected for this batch."""
    url, source, text = row["url"], row["source"], row["text"]
    if source == "Hugging Face" and not text and url.startswith("https://huggingface.co/blog/"):
        page = url
    elif source == "HF Models" and re.fullmatch(r"https://huggingface\.co/[\w-]+/[\w-][\w.-]*", url):
        page = url + "/raw/main/README.md"
    elif source == "GitHub" and re.fullmatch(r"https://github\.com/[\w-]+/[\w-][\w.-]*", url):
        page = "https://raw.githubusercontent.com" + urlsplit(url).path + "/HEAD/README.md"
    else:
        return text
    try:
        content = get(page, timeout=(4, 8), redirects=False).decode("utf-8", "replace")
    except (requests.RequestException, ValueError):
        return text
    if source == "Hugging Face":
        paragraphs = BeautifulSoup(content, "html.parser").select(".blog-content p")
        return clean(" ".join(p.get_text(" ", strip=True) for p in paragraphs))[:1600]
    content = re.sub(r"\A---\r?\n.*?\n---\r?\n", "", content, flags=re.DOTALL)
    content = re.sub(r"```.*?```|<!--.*?-->|<[^>]{1,400}>|!\[.*?\]\(.*?\)", " ", content, flags=re.DOTALL)
    return clean(text + " " + content)[:1600]


PRIMARY = {
    "openai.com", "anthropic.com", "claude.com", "huggingface.co", "arxiv.org",
    "github.com", "opencode.ai", "ollama.com", "deepseek.com", "research.google",
    "blog.google", "deepmind.google", "sakana.ai", "ptresearch.media", "vllm.ai",
    "microsoft.com", "ai.meta.com", "modelcontextprotocol.io", "x.com", "twitter.com",
}


def telegram(channel, win):
    before = None
    base = "https://t.me/s/" + channel
    for _ in range(6):
        data = get(base, params={"before": before} if before else {})
        soup = BeautifulSoup(data, "html.parser")
        posts = soup.select(".tgme_widget_message[data-post]")
        if not posts:
            if not before:
                raise ValueError("No public preview")
            break
        dates, ids = [], []
        for post in posts:
            date = post.select_one("time[datetime]")
            block = post.select_one(".tgme_widget_message_text")
            if not date or not block:
                continue
            when = timestamp(date["datetime"])
            dates.append(when)
            ids.append(int(post["data-post"].split("/")[-1]))
            if when < win.since:
                continue
            lines = [clean(line) for line in block.get_text("\n", strip=True).splitlines()]
            if not lines:
                continue
            url = "https://t.me/" + post["data-post"]
            primary = ""
            for a in block.select("a[href]"):
                href = canonical(a["href"])
                host = urlsplit(href).hostname or ""
                if any(host == d or host.endswith("." + d) for d in PRIMARY) and len(urlsplit(href).path) > 3:
                    primary = href
                    break
            title = lines[0] if len(lines[0]) > 25 else " ".join(lines)
            yield Item("TG · " + channel, primary or url, title[:165], " ".join(lines), when,
                       url if primary else "")
        if not dates or min(dates) < win.since or before == min(ids):
            break
        before = min(ids)


def x_api(token, query, win):
    start = max(win.since, win.now - 7 * DAY + 120)
    params = {"query": query, "tweet.fields": "created_at", "max_results": 50,
              "start_time": datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    for _ in range(4):
        result = api("https://api.x.com/2/tweets/search/recent", params=params,
                     headers={"Authorization": "Bearer " + token})
        for post in result.get("data", []):
            yield Item("X", "https://x.com/i/status/" + post["id"], post["text"][:150],
                       post["text"], timestamp(post["created_at"]))
        if not (cursor := result.get("meta", {}).get("next_token")):
            break
        params["next_token"] = cursor


def ollama(win):
    url = "https://ollama.com/search?o=newest&c=local"
    rules = RobotFileParser()
    rules.parse(get("https://ollama.com/robots.txt").decode().splitlines())
    if not rules.can_fetch(UA, url):
        raise PermissionError("Ollama robots.txt")
    from camoucat.sync_api import Camoucat

    with Camoucat(headless=True) as browser:
        page = browser.new_page(java_script_enabled=False, service_workers="block", user_agent=UA)
        page.route("**/*", lambda route: route.continue_() if (
            route.request.resource_type == "document" and route.request.url == url
        ) else route.abort())
        response = page.goto(url, wait_until="domcontentloaded", timeout=25000)
        if not response or response.status != 200:
            raise ValueError("Catalogue unavailable")
        cards = page.locator('#searchresults a[href^="/library/"]').evaluate_all("""
          nodes => nodes.map(a => [a.href, a.querySelector('h2')?.textContent,
              a.querySelector('[title^="Updated "]')?.title, a.querySelector('p')?.textContent])
        """)
    if not cards:
        raise ValueError("Unknown catalogue layout")
    for link, name, date, desc in cards:
        if name and date and desc:
            when = int(datetime.strptime(date, "Updated %B %d, %Y").replace(tzinfo=UTC).timestamp())
            if when >= win.since - DAY:
                yield Item("Ollama Library", link, "Ollama: " + clean(name), desc, when)


def jobs(config, x_token):
    tasks = {name: partial(feed, name, url) for name, url in config["feeds"].items()}
    for repo in config["releases"]:
        name = "GitHub · " + repo.split("/")[-1]
        tasks[name] = partial(releases, repo, name)
    for channel in config["telegram"]:
        tasks["TG · " + channel] = partial(telegram, channel)
    tasks.update({"arXiv": arxiv, "HF Papers": daily_papers, "HF Models": models,
                  "GitHub": repositories})
    if config["camoucat"]:
        tasks["Ollama Library"] = ollama
    if x_token:
        tasks["X API"] = partial(x_api, x_token, config["x_query"])
    return tasks
