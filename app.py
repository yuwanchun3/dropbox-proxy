# -*- coding: utf-8 -*-
"""
Dropbox 公开分享文件夹免费中转代理
----------------------------------
部署在 Render 免费实例上，由海外服务器访问 Dropbox，
国内浏览器直接访问本服务即可浏览 / 下载分享文件夹中的文件。

特性：
  1. 无需 Dropbox 账号、无需 access token（仅解析公开分享链接）；
  2. 网页浏览文件夹（支持子目录、分页）；
  3. 流式转发下载，不把整文件载入内存（适配 512MB 免费实例）；
  4. 透传 Range 请求，支持断点续传 / 多线程下载；
  5. 支持配置多个分享链接，页面顶部切换；
  6. 支持整包 ZIP 下载。

环境变量：
  DROPBOX_SHARE_URLS  多个分享链接用英文逗号或空格分隔；
                      不配置时使用 DEFAULT_SHARE_URLS。
  PROXY_SECRET        可选，设置后网页访问需附带 ?key=xxx，防止他人滥用。
"""

import os
import re
import html
import json
import time
import ctypes
import shutil
import hashlib
import logging
import threading
import urllib.parse

import requests
from flask import Flask, request, Response, abort, send_file

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("dropbox-proxy")

app = Flask(__name__)

# 服务端磁盘缓存目录
# 注意：Render 免费实例的 /tmp 卷有 2GB 平台配额，因此默认改放到应用目录
# （overlay 可写层，受底层物理空间约束，约 74GB 可用），可通过环境变量覆盖。
CACHE_DIR = os.environ.get(
    "CACHE_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache"))
os.makedirs(CACHE_DIR, exist_ok=True)

# 后台预取任务的进程内状态（单 worker 部署，配合线程锁）
_PREFETCH_LOCK = threading.Lock()
_PREFETCH_STATE = {}

# ---------------------------------------------------------------------------
# 配置区：默认分享链接（也可在 Render 环境变量 DROPBOX_SHARE_URLS 中覆盖）
# ---------------------------------------------------------------------------
DEFAULT_SHARE_URLS = [
    "https://www.dropbox.com/scl/fo/7l4jytyqpvdf5w9x3t8zi/ANhF2OpmfUf2yrRLLfhArjg/EventAid-B?rlkey=aq4t4jg5xerfrhfkut6tddh5w&e=1&st=0wd2qn3w&dl=0",
    "https://www.dropbox.com/scl/fo/7l4jytyqpvdf5w9x3t8zi/AJS8Vp5w5CfCxwvpdl20Qv0?rlkey=aq4t4jg5xerfrhfkut6tddh5w&e=1&dl=0",
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})


# ---------------------------------------------------------------------------
# 内存监控与 page cache 主动回收（适配 512MB 免费实例，防止写大文件 OOM）
# ---------------------------------------------------------------------------
def cgroup_memory_bytes():
    """读取容器当前内存占用（字节），兼容 cgroup v2 / v1。"""
    candidates = [
        "/sys/fs/cgroup/memory.current",                      # cgroup v2
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",       # cgroup v1
    ]
    for path in candidates:
        try:
            with open(path) as fp:
                return int(fp.read().strip())
        except Exception:
            continue
    return None


# 加载 libc，用于 posix_fadvise 主动释放 page cache
try:
    _LIBC = ctypes.CDLL("libc.so.6", use_errno=True)
except Exception:  # noqa: BLE001  # 非 Linux 环境
    _LIBC = None

# POSIX_FADV_DONTNEED：告知内核该文件区间近期不再需要，可回收其 page cache
_POSIX_FADV_DONTNEED = 4


def fadvise_dontneed(fd, offset, length):
    """对指定文件区间调用 posix_fadvise(DONTNEED)，成功返回 True。"""
    if _LIBC is None or length <= 0:
        return False
    rc = _LIBC.posix_fadvise(
        ctypes.c_int(fd), ctypes.c_longlong(offset),
        ctypes.c_longlong(length), ctypes.c_int(_POSIX_FADV_DONTNEED))
    return rc == 0


def configured_links():
    """返回 [(序号, 分享链接, 展示名), ...]。"""
    raw = os.environ.get("DROPBOX_SHARE_URLS", "").strip()
    if raw:
        urls = [u.strip() for u in re.split(r"[,\s]+", raw) if u.strip()]
    else:
        urls = DEFAULT_SHARE_URLS
    result = []
    for i, u in enumerate(urls):
        info = parse_share_url(u)
        name = info["prefix"].strip("/").split("/")[-1] or f"Link {i + 1}"
        result.append((i, u, urllib.parse.unquote(name)))
    return result


def parse_share_url(url):
    """解析 Dropbox 文件夹分享链接的各组成部分。"""
    pr = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(pr.query)
    parts = [p for p in pr.path.split("/") if p]
    # /scl/fo/<folder_id>/<hash>[/<prefix path...>]
    folder_id = parts[2] if len(parts) > 2 else ""
    folder_hash = parts[3] if len(parts) > 3 else ""
    prefix = "/".join(parts[4:]) if len(parts) > 4 else ""
    return {
        "scheme": pr.scheme,
        "netloc": pr.netloc,
        "folder_id": folder_id,
        "hash": folder_hash,
        "prefix": prefix,
        "rlkey": qs.get("rlkey", [""])[0],
    }


def build_file_url(share_url, sub_path):
    """构造文件夹内某个文件 / 子目录的分享 URL。"""
    info = parse_share_url(share_url)
    base_parts = [p for p in [info["prefix"], sub_path] if p]
    path_tail = "/".join(base_parts)
    encoded = urllib.parse.quote(path_tail)
    return (f"https://www.dropbox.com/scl/fo/{info['folder_id']}/"
            f"{info['hash']}/{encoded}?rlkey={info['rlkey']}")


# ---------------------------------------------------------------------------
# Dropbox 内部公开接口：列出分享文件夹条目（无需登录）
# ---------------------------------------------------------------------------
def list_entries(share_url, sub_path=""):
    """返回 entries: [{'is_folder','name','path','bytes'}, ...]。"""
    info = parse_share_url(share_url)
    full_sub = "/".join([p for p in [info["prefix"], sub_path] if p])
    endpoint = "https://www.dropbox.com/list_shared_link_folder_entries"

    entries = []
    cursor = None
    while True:
        data = {
            "link": share_url,
            "rlkey": info["rlkey"],
            "sub_path": full_sub,
            "link_type": "web",
            "screenshot_id": "",
            "container_path": "",
        }
        if cursor:
            data["cursor"] = cursor
        resp = SESSION.post(endpoint, data=data, timeout=45)
        if resp.status_code != 200:
            log.error("list_entries HTTP %s: %s",
                      resp.status_code, resp.text[:500])
            raise RuntimeError(
                f"Dropbox 列表接口返回 HTTP {resp.status_code}")
        payload = resp.json()
        bucket = payload.get("entries", payload)
        for item in bucket.get("entries", []):
            tag = item.get(".tag", "")
            is_folder = tag == "folder" or item.get("is_folder", False)
            item_path = (item.get("path_lower") or item.get("path")
                         or item.get("relative_path") or "")
            rel = item_path.lstrip("/")
            if info["prefix"] and rel.startswith(info["prefix"].lower()):
                rel = rel[len(info["prefix"]):].lstrip("/")
            entries.append({
                "is_folder": is_folder,
                "name": item.get("name", ""),
                "path": rel,
                "bytes": int(item.get("bytes", 0) or 0),
            })
        if bucket.get("has_more"):
            cursor = bucket.get("cursor")
        else:
            break

    entries.sort(key=lambda e: (not e["is_folder"], e["name"].lower()))
    return entries


# ---------------------------------------------------------------------------
# 鉴权（可选）
# ---------------------------------------------------------------------------
def check_secret():
    secret = os.environ.get("PROXY_SECRET", "").strip()
    if secret and request.args.get("key", "") != secret:
        abort(403, description="缺少访问密钥，请在 URL 后附加 ?key=xxx")


# ---------------------------------------------------------------------------
# 服务端磁盘缓存：先把整包下载到实例磁盘，再以支持 Range 的方式对外提供
# ---------------------------------------------------------------------------
def cache_key(share_url):
    """根据分享链接生成稳定的短哈希。"""
    return hashlib.sha1(share_url.encode("utf-8")).hexdigest()[:10]


def zip_name(share_url):
    """从分享链接解析整包 ZIP 的文件名。"""
    info = parse_share_url(share_url)
    base = info["prefix"].strip("/").split("/")[-1] or "dataset"
    base = urllib.parse.unquote(base)
    return f"{base}_{cache_key(share_url)}.zip"


def cache_paths(share_url):
    """返回 (最终文件路径, 下载中临时文件路径)。"""
    name = zip_name(share_url)
    final = os.path.join(CACHE_DIR, name)
    part = os.path.join(CACHE_DIR, name + ".part")
    return final, part


def dl1_url(share_url):
    """把分享链接转换为整包 dl=1 直链。"""
    target = re.sub(r"([?&])dl=\d+", r"\1dl=1", share_url)
    if "dl=" not in target:
        target += ("&" if "?" in target else "?") + "dl=1"
    return target


def read_progress(share_url):
    """基于磁盘文件读取当前进度（不依赖内存状态，稳健）。"""
    final, part = cache_paths(share_url)
    if os.path.exists(final):
        size = os.path.getsize(final)
        return {"done": True, "downloading": False, "cached_bytes": size,
                "final_path": final, "part_path": None}
    cur = os.path.getsize(part) if os.path.exists(part) else 0
    downloading = _PREFETCH_STATE.get(cache_key(share_url), {}).get(
        "downloading", False)
    return {"done": False, "downloading": downloading,
            "cached_bytes": cur, "final_path": None, "part_path": part}


def _prefetch_worker(share_url):
    """后台线程：内存安全地把整包写入临时文件，完成后原子改名。"""
    key = cache_key(share_url)
    final, part = cache_paths(share_url)
    try:
        with _PREFETCH_LOCK:
            _PREFETCH_STATE[key] = {"downloading": True, "error": None}
        target = dl1_url(share_url)
        log.info("后台预取开始: %s", target)
        upstream = SESSION.get(target, stream=True, allow_redirects=True,
                               headers={"User-Agent": UA}, timeout=120)
        if upstream.status_code != 200:
            raise RuntimeError(f"上游 HTTP {upstream.status_code}")
        total = int(upstream.headers.get("Content-Length", 0) or 0)
        written = 0
        region_start = 0                          # 待回收区间的起始偏移
        region_bytes = 0                          # 当前区间已写字节
        region_limit = 8 * 1024 * 1024            # 每 8MB 回收一次
        # Dropbox 整包不支持 Range，每次预取都从头完整下载
        with open(part, "wb") as fp:
            fd = fp.fileno()
            for chunk in upstream.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                fp.write(chunk)
                written += len(chunk)
                region_bytes += len(chunk)
                # 写满一个区间：先回写脏页，再主动释放该区间 page cache
                if region_bytes >= region_limit:
                    fp.flush()
                    os.fsync(fd)
                    fadvise_dontneed(fd, region_start, region_bytes)
                    region_start += region_bytes
                    region_bytes = 0
                    with _PREFETCH_LOCK:
                        _PREFETCH_STATE[key].update({
                            "written": written,
                            "mem_bytes": cgroup_memory_bytes()})
            # 处理最后不足一个区间的残余部分
            if region_bytes > 0:
                fp.flush()
                os.fsync(fd)
                fadvise_dontneed(fd, region_start, region_bytes)
        upstream.close()
        os.replace(part, final)
        log.info("后台预取完成: %s (%s 字节)", final, written)
        with _PREFETCH_LOCK:
            _PREFETCH_STATE[key] = {"downloading": False, "error": None,
                                    "total": total, "written": written,
                                    "mem_bytes": cgroup_memory_bytes()}
    except Exception as exc:  # noqa: BLE001
        log.exception("后台预取失败")
        with _PREFETCH_LOCK:
            _PREFETCH_STATE[key] = {"downloading": False, "error": str(exc),
                                    "mem_bytes": cgroup_memory_bytes()}


def start_prefetch(share_url):
    """幂等启动后台预取，返回当前进度。"""
    key = cache_key(share_url)
    with _PREFETCH_LOCK:
        state = _PREFETCH_STATE.get(key, {})
        running = state.get("downloading", False)
        final, _ = cache_paths(share_url)
        if not os.path.exists(final) and not running:
            t = threading.Thread(target=_prefetch_worker,
                                 args=(share_url,), daemon=True)
            t.start()
    return read_progress(share_url)


# ---------------------------------------------------------------------------
# 网页路由
# ---------------------------------------------------------------------------
PAGE_TPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dropbox 中转 · {title}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
         margin: 0; background: #f5f7fa; color: #1f2937; }}
  header {{ background: #1d4ed8; color: #fff; padding: 14px 22px; }}
  header select {{ padding: 6px 10px; border-radius: 6px; border: none;
                   font-size: 14px; max-width: 60%; }}
  main {{ max-width: 960px; margin: 24px auto; background: #fff;
          border-radius: 10px; box-shadow: 0 1px 4px rgba(0,0,0,.08);
          overflow: hidden; }}
  .crumbs {{ padding: 14px 20px; border-bottom: 1px solid #e5e7eb;
             font-size: 14px; word-break: break-all; }}
  .crumbs a {{ color: #1d4ed8; text-decoration: none; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ text-align: left; padding: 11px 20px; font-size: 14px;
            border-bottom: 1px solid #f0f1f3; }}
  th {{ background: #f9fafb; color: #6b7280; font-weight: 600; }}
  td.size {{ text-align: right; color: #6b7280; white-space: nowrap; }}
  a.item {{ color: #111827; text-decoration: none; }}
  a.item:hover {{ color: #1d4ed8; }}
  .tip {{ padding: 12px 20px; font-size: 13px; color: #6b7280;
          background: #f0f7ff; border-bottom: 1px solid #e5e7eb; }}
  .zipbtn {{ display: inline-block; padding: 8px 16px; background: #1d4ed8;
             color: #fff !important; border-radius: 6px; text-decoration: none;
             font-size: 13px; }}
  .zipbtn:hover {{ background: #1e40af; }}
  .empty {{ padding: 40px; text-align: center; color: #9ca3af; }}
</style>
</head>
<body>
<header>
  <form method="get" action="/" style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <strong>Dropbox 免费中转</strong>
    <input type="hidden" name="key" value="{key}">
    <select name="link" onchange="this.form.submit()">
      {options}
    </select>
  </form>
</header>
<main>
  <div class="tip">点击文件夹进入下级目录；点击文件直接下载（支持断点续传，可复制下载链接到迅雷 / IDM 等工具）。
    <br><br>
    <a class="zipbtn" href="{zip_href}">⬇ 整包下载整个文件夹（ZIP）</a>
  </div>
  <div class="crumbs">{crumbs}</div>
  <table>
    <thead><tr><th>名称</th><th style="text-align:right">大小</th></tr></thead>
    <tbody>{rows}</tbody>
  </table>
  {empty}
</main>
</body>
</html>"""


def human_size(n):
    if n <= 0:
        return "—"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024


@app.route("/")
def index():
    check_secret()
    links = configured_links()
    if not links:
        abort(500, "未配置任何分享链接")

    cur_url = request.args.get("link", links[0][1])
    if cur_url not in [u for _, u, _ in links]:
        cur_url = links[0][1]
    sub = request.args.get("path", "").strip("/")
    key = request.args.get("key", "")

    try:
        entries = list_entries(cur_url, sub)
    except Exception as exc:  # noqa: BLE001
        log.exception("列出目录失败")
        abort(502, f"无法读取 Dropbox 目录：{exc}")

    options = []
    for idx, url, name in links:
        sel = "selected" if url == cur_url else ""
        options.append(
            f'<option value="{html.escape(url)}" {sel}>'
            f'{html.escape(name)}</option>')

    crumbs = [f'<a href="/?link={urllib.parse.quote(cur_url)}&key={urllib.parse.quote(key)}">根目录</a>']
    acc = []
    for seg in sub.split("/") if sub else []:
        acc.append(seg)
        p = "/".join(acc)
        crumbs.append(
            f' / <a href="/?link={urllib.parse.quote(cur_url)}'
            f'&path={urllib.parse.quote(p)}&key={urllib.parse.quote(key)}">'
            f'{html.escape(urllib.parse.unquote(seg))}</a>')

    rows = []
    if sub:
        parent = "/".join(sub.split("/")[:-1])
        rows.append(
            f'<tr><td><a class="item" href="/?link={urllib.parse.quote(cur_url)}'
            f'&path={urllib.parse.quote(parent)}&key={urllib.parse.quote(key)}">'
            f'📁 ..</a></td><td class="size"></td></tr>')

    for e in entries:
        qs = f"link={urllib.parse.quote(cur_url)}&key={urllib.parse.quote(key)}"
        if e["is_folder"]:
            href = f"/?{qs}&path={urllib.parse.quote(e['path'])}"
            label = f"📁 {html.escape(urllib.parse.unquote(e['name']))}"
            size = ""
        else:
            href = f"/download?{qs}&path={urllib.parse.quote(e['path'])}"
            label = f"📄 {html.escape(urllib.parse.unquote(e['name']))}"
            size = human_size(e["bytes"])
        rows.append(
            f'<tr><td><a class="item" href="{href}">{label}</a></td>'
            f'<td class="size">{size}</td></tr>')

    empty = "" if rows else '<div class="empty">该文件夹为空</div>'
    info = parse_share_url(cur_url)
    title = urllib.parse.unquote(info["prefix"].split("/")[-1] or "根目录")
    zip_href = (f"/zip?link={urllib.parse.quote(cur_url)}"
                f"&key={urllib.parse.quote(key)}")

    return PAGE_TPL.format(
        title=html.escape(title), key=html.escape(key),
        options="".join(options), crumbs="".join(crumbs),
        rows="".join(rows), empty=empty, zip_href=html.escape(zip_href))


# ---------------------------------------------------------------------------
# 下载路由：流式转发，透传 Range
# ---------------------------------------------------------------------------
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-encoding",
}


@app.route("/download")
def download():
    check_secret()
    cur_url = request.args.get("link", "")
    sub_path = request.args.get("path", "").strip("/")
    if not cur_url or not sub_path:
        abort(400, "缺少 link 或 path 参数")

    target = build_file_url(cur_url, sub_path) + "&dl=1"
    log.info("下载转发: %s", target)

    fwd_headers = {"User-Agent": UA}
    if request.headers.get("Range"):
        fwd_headers["Range"] = request.headers["Range"]

    try:
        upstream = SESSION.get(target, stream=True, allow_redirects=True,
                               headers=fwd_headers, timeout=120)
    except requests.RequestException as exc:
        log.exception("连接 Dropbox 失败")
        abort(502, f"连接 Dropbox 失败：{exc}")

    if upstream.status_code not in (200, 206):
        log.error("上游 HTTP %s", upstream.status_code)
        abort(502, f"Dropbox 返回 HTTP {upstream.status_code}")

    pass_headers = [(k, v) for k, v in upstream.headers.items()
                    if k.lower() not in HOP_BY_HOP]
    if not any(k.lower() == "content-disposition" for k, _ in pass_headers):
        fname = sub_path.split("/")[-1]
        pass_headers.append((
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{urllib.parse.quote(fname)}"))

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=512 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(generate(), status=upstream.status_code,
                    headers=pass_headers, direct_passthrough=True)


# ---------------------------------------------------------------------------
# 整包 ZIP 下载：把 dl=0 改为 dl=1，流式转发整个文件夹 ZIP
# ---------------------------------------------------------------------------
@app.route("/zip")
def zip_download():
    check_secret()
    cur_url = request.args.get("link", "")
    if not cur_url:
        abort(400, "缺少 link 参数")

    target = re.sub(r"([?&])dl=\d+", r"\1dl=1", cur_url)
    if "dl=" not in target:
        target += ("&" if "?" in target else "?") + "dl=1"
    log.info("整包 ZIP 转发: %s", target)

    fwd_headers = {"User-Agent": UA}
    if request.headers.get("Range"):
        fwd_headers["Range"] = request.headers["Range"]

    try:
        upstream = SESSION.get(target, stream=True, allow_redirects=True,
                               headers=fwd_headers, timeout=120)
    except requests.RequestException as exc:
        log.exception("连接 Dropbox 失败")
        abort(502, f"连接 Dropbox 失败：{exc}")

    if upstream.status_code not in (200, 206):
        log.error("整包上游 HTTP %s", upstream.status_code)
        abort(502, f"Dropbox 返回 HTTP {upstream.status_code}")

    pass_headers = [(k, v) for k, v in upstream.headers.items()
                    if k.lower() not in HOP_BY_HOP]

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(generate(), status=upstream.status_code,
                    headers=pass_headers, direct_passthrough=True)


@app.route("/prefetch")
def prefetch_route():
    """启动（或查询）服务端磁盘预取。"""
    check_secret()
    cur_url = request.args.get("link", DEFAULT_SHARE_URLS[0])
    return start_prefetch(cur_url)


@app.route("/progress")
def progress_route():
    """查询缓存进度（基于磁盘，可反复轮询）。"""
    check_secret()
    cur_url = request.args.get("link", DEFAULT_SHARE_URLS[0])
    p = read_progress(cur_url)
    key = cache_key(cur_url)
    p["state"] = _PREFETCH_STATE.get(key, {})
    p["filename"] = zip_name(cur_url)
    p["cgroup_mem_bytes"] = cgroup_memory_bytes()
    return p


@app.route("/file")
def file_route():
    """从实例磁盘发送完整 ZIP，原生支持 Range（断点续传 / 多线程）。"""
    check_secret()
    cur_url = request.args.get("link", DEFAULT_SHARE_URLS[0])
    final, _ = cache_paths(cur_url)
    if not os.path.exists(final):
        return Response(
            response=json.dumps({"error": "文件尚未缓存完成",
                                 "progress": read_progress(cur_url)},
                                ensure_ascii=False),
            status=503, mimetype="application/json")
    return send_file(
        final, as_attachment=True, download_name=zip_name(cur_url),
        conditional=True)


@app.route("/diag")
def diag():
    """诊断：服务端磁盘、内存，以及 Render 服务器到 Dropbox 的实际带宽。"""
    check_secret()
    # 1. 磁盘
    du = shutil.disk_usage("/")
    # 1b. 挂载点与关键目录（确认 /tmp 卷与根分区的边界）
    mounts = []
    try:
        with open("/proc/mounts") as fp:
            for line in fp.read().splitlines():
                fields = line.split()
                if len(fields) >= 3 and (
                        fields[1].startswith(("/tmp", "/opt", "/")) ):
                    mounts.append({"dev": fields[0], "mount": fields[1],
                                   "fs": fields[2]})
    except Exception:
        pass
    cwd = os.getcwd()
    dirs = {}
    for label, path in (("root", "/"), ("tmp", "/tmp"),
                        ("cwd", cwd), ("src", "/opt/render/project/src")):
        try:
            u = shutil.disk_usage(path)
            dirs[label] = {"path": path, "free_gb": round(u.free / 1e9, 2),
                           "writable": os.access(path, os.W_OK)}
        except Exception as exc:
            dirs[label] = {"path": path, "error": str(exc)}
    # 2. 内存（容器，字节）
    mem_bytes = cgroup_memory_bytes()
    # 3. 服务端到 Dropbox 测速：默认拉取前 64MB 计时；speed=0 可关闭（避免预取期叠加）
    cur_url = request.args.get("link", DEFAULT_SHARE_URLS[0])
    do_speed = request.args.get("speed", "1") != "0"
    target = re.sub(r"([?&])dl=\d+", r"\1dl=1", cur_url)
    cap = 64 * 1024 * 1024
    got = 0
    dt = 0.001
    status = None
    upstream = None
    if do_speed:
        t0 = time.time()
        try:
            upstream = SESSION.get(target, stream=True, allow_redirects=True,
                                   headers={"User-Agent": UA}, timeout=60)
            status = upstream.status_code
            for chunk in upstream.iter_content(chunk_size=1024 * 1024):
                got += len(chunk)
                if got >= cap:
                    break
        except Exception as exc:  # noqa: BLE001
            return {"error": f"测速异常: {exc}", "got_bytes": got}
        finally:
            if upstream is not None:
                upstream.close()
        dt = max(time.time() - t0, 0.001)
    return {
        "disk_total_gb": round(du.total / 1e9, 2),
        "disk_free_gb": round(du.free / 1e9, 2),
        "mounts": mounts,
        "dirs": dirs,
        "cwd": cwd,
        "mem_current_mb": round(mem_bytes / 1e6, 1) if mem_bytes else None,
        "upstream_status": status,
        "fetched_mb": round(got / 1e6, 1),
        "seconds": round(dt, 2),
        "server_to_dropbox_mbps": round(got / dt / 1e6, 2),
    }


@app.route("/rangecheck")
def rangecheck():
    """诊断：验证某个单文件 dl=1 直链是否支持 Range（断点续传）。"""
    check_secret()
    src = request.args.get("url", "")
    if not src:
        abort(400, "缺少 url 参数")
    target = dl1_url(src)
    try:
        # 带 Range 只取前 1KB，避免下载大文件；allow_redirects 跟随到临时直链
        up = SESSION.get(target, stream=True, allow_redirects=True,
                         headers={"User-Agent": UA,
                                  "Range": "bytes=0-1023"}, timeout=60)
        info = {
            "final_url": up.url,
            "status_code": up.status_code,
            "accept_ranges": up.headers.get("Accept-Ranges"),
            "content_range": up.headers.get("Content-Range"),
            "content_length": up.headers.get("Content-Length"),
            "content_type": up.headers.get("Content-Type"),
            "etag": up.headers.get("ETag"),
        }
        up.close()
        return info
    except requests.RequestException as exc:
        abort(502, f"连接 Dropbox 失败：{exc}")


@app.route("/fetch")
def fetch():
    """通用单文件流式转发：接受任意单文件分享链接，透传 Range，支持断点续传。"""
    check_secret()
    src = request.args.get("url", "")
    if not src:
        abort(400, "缺少 url 参数")
    target = dl1_url(src)
    # 从链接路径末段解析文件名
    info = parse_share_url(src)
    fname = (urllib.parse.unquote(info["prefix"].split("/")[-1])
             or "download")

    fwd_headers = {"User-Agent": UA}
    if request.headers.get("Range"):
        fwd_headers["Range"] = request.headers["Range"]

    try:
        upstream = SESSION.get(target, stream=True, allow_redirects=True,
                               headers=fwd_headers, timeout=120)
    except requests.RequestException as exc:
        abort(502, f"连接 Dropbox 失败：{exc}")

    if upstream.status_code not in (200, 206):
        upstream.close()
        abort(502, f"Dropbox 返回 HTTP {upstream.status_code}")

    pass_headers = [(k, v) for k, v in upstream.headers.items()
                    if k.lower() not in HOP_BY_HOP]
    if not any(k.lower() == "content-disposition" for k, _ in pass_headers):
        pass_headers.append((
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{urllib.parse.quote(fname)}"))

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=512 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(generate(), status=upstream.status_code,
                    headers=pass_headers, direct_passthrough=True)


@app.route("/healthz")
def healthz():
    return {"status": "ok"}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
