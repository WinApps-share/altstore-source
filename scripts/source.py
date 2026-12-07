#!/usr/bin/env python3
"""Build the public Classic feed and optionally check opted-in GitHub apps."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = {
    "name": "WinApps 应用源",
    "identifier": "io.github.winapps-share.apps",
    "iconURL": "https://cdn.winapps.cc/images/winapps_logo300x300.webp",
}
LEGACY = {"version": "version", "versionDate": "date", "downloadURL": "downloadURL", "size": "size"}
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*")
SLUG = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
BUNDLE = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
MAX_IPA = 300 * 1024 * 1024
MAX_PLIST = 1024 * 1024
DEFAULT_TIMEOUT = 300


def require(ok, message):
    if not ok:
        raise ValueError(message)


@contextmanager
def app_deadline(seconds):
    # The CLI runs on macOS and Linux, in the main thread.
    def expired(_signum, _frame):
        raise TimeoutError("App 检查达到总时限")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@dataclass(frozen=True)
class DownloadProgress:
    received: int
    total: int

    @property
    def percent(self):
        return self.received * 100 // self.total

    def __str__(self):
        return f"下载安装包：{self.percent}%（{self.received / 1048576:.1f}/{self.total / 1048576:.1f} MiB）"


class TerminalReporter:
    def __init__(self, name, stream):
        self.name = name
        self.stream = stream
        self.in_place = stream.isatty() and os.environ.get("TERM") != "dumb" and not os.environ.get("CI")
        self.active_bar = False
        self.phase = "开始检查"

    def __call__(self, event):
        self.phase = str(event)
        if self.in_place and isinstance(event, DownloadProgress):
            try:
                columns = os.get_terminal_size(self.stream.fileno()).columns
            except (OSError, ValueError):
                columns = 80
            stats = f"{event.percent:3d}%  {event.received / 1048576:.1f}/{event.total / 1048576:.1f} MiB"
            name = self.name[:24]
            width = min(30, columns - len(name) - len(stats) - 7)
            if width >= 8:
                filled = width * event.percent // 100
                bar = "#" * filled + "-" * (width - filled)
                print(f"\r\x1b[2K{name}  [{bar}] {stats}", end="", file=self.stream, flush=True)
                self.active_bar = True
                return
        self.finish()
        print(f"{self.name}：{self.phase}", file=self.stream, flush=True)

    def finish(self):
        if self.active_bar:
            print(file=self.stream, flush=True)
            self.active_bar = False


def download_chunks(response, out, size, report):
    digest = hashlib.sha256()
    received = 0
    last = time.monotonic()
    while chunk := response.read1(256 * 1024):
        received += len(chunk)
        require(received <= size, "下载大小和上游声明不符")
        digest.update(chunk)
        out.write(chunk)
        now = time.monotonic()
        if now - last >= 2 or received == size:
            report(DownloadProgress(received, size))
            last = now
    require(received == size, "下载大小和上游声明不符")
    return digest


def json_text(data):
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def load_json(path):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            require(key not in obj, f"重复 JSON 字段：{key}")
            obj[key] = value
        return obj
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def valid_https(value):
    if not isinstance(value, str) or re.search(r"[\s\\]", value):
        return False
    url = urllib.parse.urlsplit(value)
    return url.scheme == "https" and bool(url.hostname) and url.username is None and url.password is None


def dotted(value):
    require(isinstance(value, str) and len(value) <= 48 and VERSION.fullmatch(value), "无效的点分版本号")
    return tuple(int(n) for n in value.split("."))


def order_key(value):
    return (dotted(value["version"]), dotted(value.get("buildVersion", "0")))


def github_release_repo(url):
    require(isinstance(url, str), "url 必须是完整的 GitHub 仓库地址")
    match = re.fullmatch(r"https://github[.]com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/releases)?/?", url)
    require(bool(match) and not any(part in (".", "..") for part in match[1].split("/")),
            "url 必须是 HTTPS GitHub 仓库首页或 Releases 页地址")
    return match[1]


def compile_asset_regex(pattern):
    require(isinstance(pattern, str) and 0 < len(pattern.strip()) and len(pattern) <= 160,
            "regex 必须是非空正则表达式（最多 160 个字符）")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as err:
        raise ValueError(f"无效的 regex：{err}") from err


def check_app(app, slug):
    require(isinstance(app, dict), f"{slug}：清单必须是对象")
    for field in ("name", "bundleIdentifier", "developerName", "localizedDescription"):
        require(isinstance(app.get(field), str) and app[field].strip(), f"{slug}：缺少 {field}")
    require(bool(BUNDLE.fullmatch(app["bundleIdentifier"])), f"{slug}：Bundle ID 格式无效")
    require(valid_https(app.get("iconURL")), f"{slug}：图标必须是 HTTPS")
    require(not (set(app) & (set(LEGACY) | {"marketplaceID"})), f"{slug}：请勿填写兼容字段或 PAL 字段")
    versions = app.get("versions")
    require(isinstance(versions, list) and versions, f"{slug}：至少需要一个版本")
    seen = set()
    for item in versions:
        require(isinstance(item, dict), f"{slug}：版本必须是对象")
        k = order_key(item)
        require(k not in seen, f"{slug}：版本和 Build 重复")
        seen.add(k)
        require(valid_https(item.get("downloadURL")), f"{slug}：下载地址必须是 HTTPS")
        require(type(item.get("size")) is int and item["size"] > 0, f"{slug}：下载大小必须为正整数")
        date = item.get("date")
        require(isinstance(date, str) and re.match(r"^\d{4}-\d{2}-\d{2}", date), f"{slug}：缺少 ISO 日期")
        dt.datetime.fromisoformat(date)
        for field in ("minOSVersion", "maxOSVersion"):
            if field in item:
                dotted(item[field])
        if "minOSVersion" in item and "maxOSVersion" in item:
            require(dotted(item["minOSVersion"]) <= dotted(item["maxOSVersion"]), f"{slug}：iOS 版本范围无效")
    if "update" in app:
        rule = app["update"]
        require(isinstance(rule, dict) and set(rule) == {"type", "url", "regex"},
                f"{slug}：update 需要 type、url、regex")
        require(rule["type"] == "github-release", f"{slug}：未知上游类型")
        github_release_repo(rule["url"])
        compile_asset_regex(rule["regex"])


def build(apps):
    result, bundle_ids = [], set()
    for slug, app in sorted(apps.items()):
        check_app(app, slug)
        bundle = app["bundleIdentifier"].casefold()
        require(bundle not in bundle_ids, f"{slug}：重复 Bundle ID")
        bundle_ids.add(bundle)
        entry = {k: v for k, v in app.items() if k not in {"update", "versions"}}
        entry.update({old: app["versions"][0][new] for old, new in LEGACY.items()})
        entry["versions"] = app["versions"]
        result.append(entry)
    require(bool(result), "拒绝生成空源")
    return {**SOURCE, "apps": result, "news": []}


def atomic_text(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            file.write(data)
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


class AssetRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = urllib.parse.urlsplit(newurl).hostname
        if (not valid_https(newurl) or not host or
                (host != "github.com" and not host.endswith(".githubusercontent.com"))):
            raise ValueError("下载跳转不在 GitHub 的 HTTPS 域名内")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def github_token():
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if token := os.environ.get(name, "").strip():
            return token
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return ""
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def github_http_hint(err, authenticated):
    if err.code not in (403, 429):
        return None
    headers = err.headers or {}
    suffix = ""
    if headers.get("X-RateLimit-Remaining") == "0":
        reset = headers.get("X-RateLimit-Reset", "")
        if reset.isascii() and reset.isdecimal() and len(reset) <= 11:
            suffix = "，重置时间 " + dt.datetime.fromtimestamp(int(reset), tz=dt.timezone.utc).isoformat()
        return f"GitHub API {err.code}：请求额度已用完{suffix}"
    retry = headers.get("Retry-After", "")
    if retry.isascii() and retry.isdecimal() and len(retry) <= 9:
        return f"GitHub API {err.code}：请在 {retry} 秒后重试"
    if err.code == 403:
        hint = "已带认证，请检查仓库权限或 GitHub 限流" if authenticated else "未带认证，请检查 GitHub CLI 登录状态或 Token"
        return f"GitHub API 403：{hint}"
    return "GitHub API 429：请求过多，请稍后重试"


def latest_release(repo):
    url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    headers = {"User-Agent": "winapps-altstore-source", "Accept": "application/vnd.github+json"}
    token = github_token()
    if token:
        headers["Authorization"] = "Bearer " + token
    # Release API has no need to follow redirects with a bearer token.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(urllib.request.Request(url, headers=headers), timeout=25) as r:
            data = r.read(4 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as err:
        if hint := github_http_hint(err, bool(token)):
            raise ValueError(hint) from None
        raise
    require(len(data) <= 4 * 1024 * 1024, "Release API 返回内容过大")
    releases = json.loads(data)
    require(isinstance(releases, list), "Release API 返回格式无效")
    return next((r for r in releases if not r.get("draft") and not r.get("prerelease")), None)


def pick_asset(release, rule):
    regex = compile_asset_regex(rule["regex"])
    candidates = []
    for asset in release.get("assets", []):
        name = asset.get("name")
        if isinstance(name, str) and len(name) <= 255 and name.lower().endswith(".ipa") and regex.fullmatch(name):
            candidates.append(asset)
    require(len(candidates) <= 1, "匹配到多个 IPA，请收紧文件名规则")
    return candidates[0] if candidates else None


def read_ipa(path):
    with zipfile.ZipFile(path) as archive:
        matches = [i for i in archive.infolist() if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", i.filename)]
        require(len(matches) == 1, "IPA 缺少唯一的主应用 Info.plist")
        require(0 < matches[0].file_size <= MAX_PLIST, "Info.plist 大小异常")
        with archive.open(matches[0]) as file:
            data = file.read(MAX_PLIST + 1)
        require(len(data) <= MAX_PLIST, "Info.plist 大小异常")
        return plistlib.loads(data)


def fetch_metadata(asset, repo, *, report=lambda _: None):
    url, size = asset["browser_download_url"], asset["size"]
    require(type(size) is int and 0 < size <= MAX_IPA, "IPA 大小超出限制")
    require(isinstance(url, str) and url.startswith(f"https://github.com/{repo}/releases/download/"),
            "IPA 地址不属于配置的 GitHub 仓库")
    request = urllib.request.Request(url, headers={"User-Agent": "winapps-altstore-source"})
    with tempfile.TemporaryDirectory() as folder:
        ipa = Path(folder) / "app.ipa"
        report(DownloadProgress(0, size))
        with urllib.request.build_opener(AssetRedirect).open(request, timeout=25) as response, ipa.open("wb") as out:
            digest = download_chunks(response, out, size, report)
        report("校验安装包并读取版本信息")
        if asset.get("digest"):
            require(asset["digest"] == "sha256:" + digest.hexdigest(), "IPA 校验和不符")
        return read_ipa(ipa)


def check_update(app, *, force=False, fetch_release=latest_release, read_metadata=None, report=lambda _: None):
    rule = app["update"]
    repo = github_release_repo(rule["url"])
    report("查询 GitHub Releases")
    release = fetch_release(repo)
    if not release:
        return None, "没有正式发布"
    asset = pick_asset(release, rule)
    if not asset:
        return None, "上游发布未附匹配的 IPA，保留现有版本"
    current = app["versions"][0]
    if not force and asset.get("browser_download_url") == current["downloadURL"]:
        return None, "下载地址不变"
    meta = read_metadata(asset, repo) if read_metadata else fetch_metadata(asset, repo, report=report)
    require(meta.get("CFBundleIdentifier") == app["bundleIdentifier"], "IPA 的 Bundle ID 与清单不一致")
    entry = {
        "version": meta.get("CFBundleShortVersionString"),
        "buildVersion": meta.get("CFBundleVersion"),
        "date": release.get("published_at"),
        "downloadURL": asset["browser_download_url"],
        "size": asset["size"],
    }
    require(bool(entry["buildVersion"]), "IPA 未声明 Build")
    require(bool(meta.get("MinimumOSVersion")), "IPA 未声明最低 iOS 版本，需人工核对")
    entry["minOSVersion"] = meta["MinimumOSVersion"]
    latest, candidate = order_key(current), order_key(entry)
    if candidate < latest:
        return None, "上游安装包版本更旧，未降级"
    if candidate[0] == latest[0]:
        if candidate == latest and not force:
            return None, "包内版本未增加"
        refreshed = {**current, **entry}
        return {**app, "versions": [refreshed, *app["versions"][1:]]}, "已更新同版本条目"
    next_app = {**app, "versions": [entry, *app["versions"]]}
    return next_app, entry["version"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    builder = sub.add_parser("build")
    builder.add_argument("--check", action="store_true")
    updater = sub.add_parser("update")
    updater.add_argument("app", nargs="?", help="apps 中的清单文件名，不含 .json")
    output_mode = updater.add_mutually_exclusive_group()
    output_mode.add_argument("--dry-run", action="store_true", help="只检查，不写任何清单")
    output_mode.add_argument("--preview", action="store_true", help="只将结果写到独立测试目录")
    updater.add_argument("--force", action="store_true", help="同版本也重新校验并更新现有条目")
    updater.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="每个 App 的检查总时限，单位秒（默认 300）")
    args = parser.parse_args()
    if args.command == "update" and not 1 <= args.timeout <= 3600:
        updater.error("--timeout 必须在 1 至 3600 秒之间")
    paths = {p.stem: p for p in sorted((ROOT / "apps").glob("*.json"))}
    apps = {name: load_json(path) for name, path in paths.items()}
    require(all(SLUG.fullmatch(name) for name in paths), "清单文件名应使用小写字母、数字、连字符或下划线")
    feed = ROOT / "apps.json"
    output = json_text(build(apps))
    if args.command == "build":
        if args.check:
            require(feed.read_bytes() == output.encode("utf-8"), "apps.json 未同步，请重新 build")
        else:
            atomic_text(feed, output)
        return 0
    require(not args.app or args.app in apps, "找不到指定的 App")
    changes, rows, failures = {}, [], 0
    for name in [args.app] if args.app else sorted(apps):
        app = apps[name]
        if "update" not in app:
            rows.append((name, "手动维护", "未启用自动检查"))
            continue
        report = TerminalReporter(name, sys.stderr)
        try:
            with app_deadline(args.timeout):
                changed, detail = check_update(app, force=args.force, report=report)
            if changed:
                check_app(changed, name)
                changes[name] = changed
            status = "无更新"
            if changed:
                status = "已生成测试清单" if args.preview else "待更新" if args.dry_run else "已更新"
            rows.append((name, status, detail))
        except Exception as err:
            failures += 1
            if isinstance(err, TimeoutError) or (isinstance(err, urllib.error.URLError) and isinstance(err.reason, TimeoutError)):
                detail = f"超时，最后步骤：{report.phase}"
                report.finish()
                print(f"{name}：{detail}", file=sys.stderr, flush=True)
            elif isinstance(err, urllib.error.HTTPError):
                detail = f"上游 HTTP {err.code}"
            elif isinstance(err, ValueError) and type(err) is ValueError:
                detail = str(err)
            else:
                detail = f"读取失败（{type(err).__name__}）"
            rows.append((name, "失败", detail))
        finally:
            report.finish()
    force_output = None
    if changes and not args.dry_run:
        print("正在生成订阅文件…", file=sys.stderr, flush=True)
        output = json_text(build({**apps, **changes}))
        if args.preview:
            force_output = Path(tempfile.mkdtemp(prefix="altstore-preview-"))
            (force_output / "apps").mkdir()
        for name, app in changes.items():
            target = force_output / "apps" / paths[name].name if force_output else paths[name]
            atomic_text(target, json_text(app))
        atomic_text(force_output / "apps.json" if force_output else feed, output)
        if force_output:
            print(f"测试订阅已生成：{force_output / 'apps.json'}")
    summary = ["## AltStore 源检查", "", "| App | 结果 | 备注 |", "| --- | --- | --- |"]
    for name, status, detail in rows:
        safe = str(detail).replace("|", "／").replace("<", "＜").replace(">", "＞").replace("\n", " ")
        print(f"{name}：{status}，{safe}")
        summary.append(f"| {name} | {status} | {safe} |")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write("\n".join(summary) + "\n")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(f"failures={failures}\n")
            if force_output:
                file.write(f"force_output={force_output}\n")
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as err:
        print(err, file=sys.stderr)
        sys.exit(1)
