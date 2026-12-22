#!/usr/bin/env python3
"""文献调研小工具。只读取公开网页和 PDF，不修改其他文件。

  survey.py search "abs:glass AND abs:detection" [-n 10]   检索 arXiv 的标题和摘要
  survey.py read   URL 词 [词 ...] [--width 1200]           打印网页或 PDF 中每个词附近的原文
  survey.py figure URL "Table 2" [--out 目录]               把含有该图表标题的整页存成 PNG，用来看原表
  survey.py check  证据.jsonl [--out 结果.json]              逐条核对原句是否真的在链接页面上

读取网页只需要标准库；读取 PDF 需要 PyMuPDF（pip install pymupdf）。
下载过的页面放在缓存目录，默认是系统临时目录下的 survey-cache，可用 --cache 指定，用完可以删除。
"""
import argparse
import concurrent.futures
import hashlib
import html
import json
import os
import re
import site
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HEADERS = {"User-Agent": "literature-search/1.0", "Accept": "text/html,application/pdf,*/*"}
MAX_BYTES = 40_000_000
WINDOW = 12                       # 计算相似度时，每次比较的连续字符数

net_lock, pdf_lock = threading.Lock(), threading.Lock()
last_visit, texts = {}, {}


class Unreadable(Exception):
    """页面打不开或读不出文字"""


def pymupdf():
    if site.getusersitepackages() not in sys.path:      # python3 -I 不会自动加载用户目录里的包
        sys.path.append(site.getusersitepackages())
    try:
        import pymupdf as module
    except ImportError:
        try:
            import fitz as module
        except ImportError:
            raise Unreadable("读取 PDF 需要 PyMuPDF：pip install pymupdf")
    module.TOOLS.mupdf_display_errors(False)
    return module


def wait_turn(host):
    """同一站点的请求错开：arXiv 检索接口间隔 3 秒，arXiv 正文间隔 1.5 秒，其他站点 0.3 秒"""
    gap = 3.0 if host == "export.arxiv.org" else 1.5 if host.endswith("arxiv.org") else 0.3
    with net_lock:
        start = max(time.time(), last_visit.get(host, 0) + gap)
        last_visit[host] = start
    time.sleep(max(0, start - time.time()))


def fetch(url, cache=None):
    """读取一个页面。给了缓存目录就先查缓存；检索结果会变，不走缓存"""
    url = urllib.parse.quote(url.split("#")[0].strip(), safe="%/:=&?~+!$,;'@()*[]")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise Unreadable("只支持 http 和 https 链接" if url else "没有链接")
    path = cache and os.path.join(cache, hashlib.md5(url.encode()).hexdigest())
    if path and os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    wait_turn(parts.hostname or "")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=25) as r:
            data = r.read(MAX_BYTES)
    except Exception as e:
        raise Unreadable(f"打不开：{e}")
    if path:
        os.makedirs(cache, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    return data


def is_pdf(data):
    return b"%PDF-" in data[:1024]


def to_text(data):
    """网页或 PDF 的纯文字。同一页面常被引用多次，只转换一次"""
    key = hashlib.md5(data).hexdigest()
    if key not in texts:
        if is_pdf(data):
            with pdf_lock:                              # PyMuPDF 不支持多线程
                with pymupdf().open(stream=data, filetype="pdf") as doc:
                    text = " ".join(page.get_text() for page in doc)
        else:
            text = data.decode("utf-8", "ignore")
            text = re.sub(r"(?is)<(script|style|annotation[^>]*)\b.*?</\1>", " ", text)
            text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", text))
        texts[key] = text
    return texts[key]


def addresses(url):
    """arXiv 的同一篇论文依次尝试网页版、PDF 和摘要页"""
    m = re.search(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5}(?:v\d+)?)", url)
    return [f"https://arxiv.org/{kind}/{m[1]}" for kind in ("html", "pdf", "abs")] if m else [url]


def first_readable(url, cache):
    error = Unreadable("没有链接")
    for address in addresses(url):
        try:
            text = to_text(fetch(address, cache))
            if text.strip():
                return address, text
            error = Unreadable("页面没有文字")
        except Unreadable as e:
            error = e
    raise error


# ---------- check ----------

def squeeze(s):
    """只留字母、数字、汉字、小数点和百分号，抹平排版差异"""
    s = unicodedata.normalize("NFKC", s).lower().replace("\u00ad", "")
    s = re.sub(r"\\[a-z]+", " ", s)                     # arXiv 网页版会把公式再写一遍 LaTeX
    s = re.sub(r"[^a-z0-9.%\u4e00-\u9fff]+", " ", s)
    s = re.sub(r"\b(\d[\d. ]*%?) \1(?![\d.])", r"\1", s)
    return s.replace(" ", "")


def similarity(quote, text):
    """1.0 表示逐字对上；否则是原句中能在页面上找到的连续片段所占比例"""
    q, t = squeeze(quote), squeeze(text)
    if not q:
        return 0.0
    if q in t:
        return 1.0
    pieces = [squeeze(p) for p in re.split(r"\.\.\.|…", quote)]
    if len(pieces) > 1 and all(len(p) >= WINDOW and p in t for p in pieces):
        return 0.99                                     # 中间用省略号断开，各段都对得上
    runs = [q[i:i + WINDOW] for i in range(max(1, len(q) - WINDOW + 1))]
    return round(min(0.98, sum(r in t for r in runs) / len(runs)), 2)


def numbers(s):
    s = re.sub(r"(?<=\d),(?=\d{3})", "", unicodedata.normalize("NFKC", str(s)))
    return re.findall(r"\d+(?:\.\d+)?", s)


def check_row(row, cache):
    best, page, errors, title_found = 0.0, "", [], False
    title = str(row.get("title") or "")
    for address in addresses(str(row.get("url") or "")):
        try:
            text = to_text(fetch(address, cache))
        except Unreadable as e:
            errors.append(str(e))
            continue
        score = similarity(str(row.get("quote") or ""), text)
        title_found = title_found or not title or similarity(title, text[:20000]) >= 0.6
        if score > best or not page:
            best, page = score, address
        if best >= 0.99:
            break
    in_quote = numbers(row.get("quote") or "")
    absent = [n for n in dict.fromkeys(numbers(row.get("number") or "")) if n not in in_quote]
    return dict(row, score=best, page=page, errors=errors, title_found=title_found, numbers_not_in_quote=absent)


def check(args):
    rows, broken = [], 0
    with open(args.file, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if line.strip():
                try:
                    rows.append(dict(json.loads(line)))
                except (ValueError, TypeError) as e:
                    broken += 1
                    print(f"第 {n} 行不是合法的 JSON 对象，已跳过：{e}")
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda r: check_row(r, args.cache), rows))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=1)
    exact = [r for r in results if r["score"] >= 0.99]
    near = [r for r in results if 0.6 <= r["score"] < 0.99]
    lost = [r for r in results if r["score"] < 0.6]
    print(f"共 {len(results)} 条：逐字对上 {len(exact)}，接近 {len(near)}，没找到或页面打不开 {len(lost)}")
    for label, group in (("接近", near), ("没找到", lost)):
        for r in group:
            reason = "" if r["page"] else "；".join(dict.fromkeys(r["errors"]))
            print(f"  {label} {r.get('id')}（{r['score']}）{r.get('url')} {reason}")
    for r in exact:
        if not r["title_found"]:
            print(f"  题名不在页面上 {r.get('id')}：{r.get('title')}，确认链接是不是原始出处")
    for r in results:
        if r["numbers_not_in_quote"]:
            print(f"  数字不在原句里 {r.get('id')}：{', '.join(r['numbers_not_in_quote'])}，请回到原表确认")
    return 1 if near or lost or broken else 0


# ---------- read / figure / search ----------

def read(args):
    address, text = first_readable(args.url, args.cache)
    text = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text))      # PDF 常把 fi 存成一个字符
    print(f"{address}（{len(text)} 字符）")
    shown, half = [], args.width // 2
    for word in args.words:
        pattern = "(?:- )?".join(map(re.escape, unicodedata.normalize("NFKC", word)))      # 单词可能在行末断开
        hits = [m.start() for m in re.finditer(pattern, text, re.I)]
        print(f"\n[{word}] 共 {len(hits)} 处")
        for at in hits:
            if len(shown) >= args.max:
                break
            if all(abs(at - s) > half for s in shown):  # 已经打印过附近的内容就跳过
                shown.append(at)
                print(f"... {text[max(0, at - half):at + half]} ...")
    return 0


def figure(args):
    m = re.search(r"arxiv\.org/(?:abs|html|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?)", args.url)
    data = fetch(f"https://arxiv.org/pdf/{m[1]}" if m else args.url, args.cache)
    if not is_pdf(data):
        raise Unreadable("这个链接不是 PDF")
    module, saved = pymupdf(), 0
    os.makedirs(args.out, exist_ok=True)
    with module.open(stream=data, filetype="pdf") as doc:
        for n, page in enumerate(doc, 1):
            if page.search_for(args.caption):
                path = os.path.join(args.out, f"page-{n}.png")
                page.get_pixmap(matrix=module.Matrix(2.2, 2.2)).save(path)
                print(path)
                saved += 1
    if not saved:
        print(f"全文没有找到 {args.caption}")
    return 0 if saved else 1


def search(args):
    query = args.query if ":" in args.query else " AND ".join("all:" + w for w in args.query.split())
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": query, "max_results": args.n, "sortBy": "relevance"})
    atom = "{http://www.w3.org/2005/Atom}"
    entries = ET.fromstring(fetch(url)).findall(atom + "entry")
    for e in entries:
        get = lambda tag: re.sub(r"\s+", " ", e.findtext(atom + tag) or "").strip()
        print(f"{get('id').split('/abs/')[-1]}  {get('published')[:10]}  {get('title')}\n    {get('summary')[:args.width]}")
    print(f"共 {len(entries)} 条。没有结果只说明这组检索词没查到。")
    return 0


def main():
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "survey-cache"), help="缓存目录")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("search", parents=[shared], help="检索 arXiv")
    p.add_argument("query")
    p.add_argument("-n", type=int, default=10)
    p.add_argument("--width", type=int, default=400, help="摘要显示的字符数")
    p.set_defaults(run=search)

    p = commands.add_parser("read", parents=[shared], help="查看关键词附近的原文")
    p.add_argument("url")
    p.add_argument("words", nargs="+")
    p.add_argument("--width", type=int, default=1200, help="每段显示的字符数")
    p.add_argument("--max", type=int, default=12, help="最多显示几段")
    p.set_defaults(run=read)

    p = commands.add_parser("figure", parents=[shared], help="把图表所在页存成图片")
    p.add_argument("url")
    p.add_argument("caption")
    p.add_argument("--out", default="figures")
    p.set_defaults(run=figure)

    p = commands.add_parser("check", parents=[shared], help="核对原句")
    p.add_argument("file")
    p.add_argument("--out", help="把逐条结果存成 JSON")
    p.set_defaults(run=check)

    args = parser.parse_args()
    try:
        return args.run(args)
    except (Unreadable, OSError) as e:                  # OSError：本地文件不存在或目录写不进去
        print(e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
