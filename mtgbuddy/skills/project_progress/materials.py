"""Read only explicitly submitted Google Workspace resources."""
import base64
import io
import json
import re
import time
from datetime import datetime, timezone
from email.utils import parseaddr
from html import unescape
from http.client import HTTPException, HTTPSConnection
from urllib.parse import parse_qs, quote, urlencode, urlsplit


_LINK = re.compile(r"https://[^\s<>]+")
_ID = r"([A-Za-z0-9_-]{1,200})"
_LIMIT = 8_000_000
PDF_LIMIT = _LIMIT


class MaterialError(ValueError):
    def __init__(self, message, *, reason="format"):
        super().__init__(message)
        self.reason = reason


def material_link(text, *, versioned=False):
    matches = _LINK.findall(text)
    if len(matches) != 1:
        sources = "Google 文档、表格或 Drive PDF" if versioned else "Google 文档、表格、Gmail 邮件线程或 Drive PDF"
        raise MaterialError(f"请一次发一条{sources}链接。")
    link = re.split(r"[。，；）】」]", matches[0], maxsplit=1)[0].rstrip(",;)")
    try:
        url = urlsplit(link)
        if url.port is not None or url.username or url.password:
            raise ValueError
    except ValueError:
        raise MaterialError("材料链接格式无效。") from None
    patterns = {
        "docs.google.com": (("doc", "document/d", "edit"), ("sheet", "spreadsheets/d", "edit")),
        "drive.google.com": (("pdf", "file/d", "view"),),
    }
    for kind, prefix, view in patterns.get(url.hostname, ()):
        if match := re.fullmatch(rf"/{prefix}/{_ID}(?:/.*)?", url.path):
            parameters = {**parse_qs(url.query), **parse_qs(url.fragment)}
            gid = parameters.get("gid", [None])[0]
            if kind == "sheet" and gid is not None and not re.fullmatch(r"[0-9]+", gid):
                raise MaterialError("表格链接的页签标识无效。")
            if kind == "sheet" and versioned:
                if gid is None:
                    raise MaterialError("请打开要导入的 Sheets 页签，再复制带有页签标识的链接。")
                gid = gid.lstrip("0") or "0"
            canonical = f"https://{url.hostname}/{prefix}/{match[1]}/{view}"
            if kind == "sheet" and gid:
                canonical += f"#gid={gid}"
            return kind, match[1], canonical, gid
    if not versioned and url.hostname == "mail.google.com" and re.fullmatch(r"/mail/u/\d+/?", url.path):
        match = re.fullmatch(r"(?:inbox|all|sent|starred)/([0-9a-f]{8,64})", url.fragment, re.I)
        if match:
            return "mail", match[1], f"https://mail.google.com{url.path}#all/{match[1]}", None
        raise MaterialError("这条 Gmail 网页链接缺少可直接读取的线程标识。可先把邮件正文发给我。")
    raise MaterialError("这条链接不属于当前支持的材料来源。")


def _request(host, path, token):
    for attempt in range(2):
        try:
            return _get(host, path, token)
        except MaterialError as error:
            if error.reason != "transient" or attempt:
                raise
            time.sleep(0.25)


def _get(host, path, token):
    connection = HTTPSConnection(host, timeout=12)
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        if response.status == 401:
            raise MaterialError("Google 访问授权已过期。请更新授权后重发链接。", reason="auth")
        if response.status == 403:
            try:
                error = json.loads(response.read(32768)).get("error", {})
                reasons = {item["reason"] for item in error.get("errors", [])}
                reasons.update(item.get("reason") for item in error.get("details", []) if isinstance(item, dict))
            except (AttributeError, KeyError, TypeError, ValueError):
                reasons = set()
            if reasons & {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "RATE_LIMIT_EXCEEDED",
                          "QUOTA_EXCEEDED"}:
                raise MaterialError("Google 暂时限制了读取次数，请稍后重发链接。", reason="quota")
            if reasons & {"insufficientPermissions", "accessNotConfigured", "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
                          "SERVICE_DISABLED"}:
                raise MaterialError("Google 读取授权或 API 配置不足，请核对后重发链接。", reason="auth")
            raise MaterialError("当前无法访问这份材料。请核对文件授权后重发链接。", reason="inaccessible")
        if response.status == 404:
            raise MaterialError("找不到这份材料，或账号无权打开。请核对后重发链接。", reason="inaccessible")
        if response.status == 429:
            raise MaterialError("Google 暂时限制了读取次数，请稍后重发链接。", reason="quota")
        if 500 <= response.status < 600:
            raise MaterialError("材料来源暂时不可用，请稍后重发链接。", reason="transient")
        if response.status != 200:
            raise MaterialError("材料来源暂时不可用，请稍后重发链接。")
        body = response.read(_LIMIT + 1)
        if len(body) > _LIMIT:
            raise MaterialError("材料超出当前单次读取范围。")
        return body
    except (OSError, HTTPException):
        raise MaterialError("暂时无法连接材料来源，请稍后重发链接。", reason="transient") from None
    finally:
        connection.close()


def _paragraphs(value):
    if isinstance(value, list):
        for part in value:
            yield from _paragraphs(part)
    elif isinstance(value, dict):
        if paragraph := value.get("paragraph"):
            yield "".join(item.get("textRun", {}).get("content", "") for item in paragraph.get("elements", []))
        else:
            for key in ("content", "table", "tableRows", "tableCells"):
                yield from _paragraphs(value.get(key))


def _tabs(tabs):
    for tab in tabs:
        yield tab
        yield from _tabs(tab.get("childTabs", []))


def _mail_parts(node):
    if node.get("filename"):
        return
    if node.get("mimeType") in ("text/plain", "text/html") and (encoded := node.get("body", {}).get("data")):
        decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8", "replace")
        if node["mimeType"] == "text/html":
            decoded = unescape(re.sub(r"<[^>]+>", " ", decoded))
        yield node["mimeType"], decoded
    for child in node.get("parts", []):
        yield from _mail_parts(child)


def _pdf_pages(body):
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        raise MaterialError("本机尚未配备 PDF 文本读取组件。") from None
    try:
        reader = PdfReader(io.BytesIO(body))
        if reader.is_encrypted or len(reader.pages) > 80:
            raise MaterialError("当前无法读取加密或超过 80 页的 PDF。")
        return [page.extract_text() for page in reader.pages]
    except PdfReadError:
        raise MaterialError("无法打开这份 PDF。") from None


def uploaded_pdf(body, filename, source_key, received_at):
    if not body.startswith(b"%PDF-"):
        raise MaterialError("这份附件不是可读取的 PDF。")
    entries = [
        {"anchor": f"第 {number} 页", "text": page.strip(), "author": None, "source_at": received_at, "url": None}
        for number, page in enumerate(_pdf_pages(body), 1) if page and page.strip()
    ]
    _validate_entries(entries)
    return {"kind": "pdf", "title": filename, "url": source_key, "entries": entries, "time_label": "上传"}


def _validate_entries(entries):
    if not entries:
        raise MaterialError("未找到可读取的正文。扫描件可以先发文字版。")
    if len(entries) > 400 or sum(len(item["text"]) for item in entries) > 120_000:
        raise MaterialError("材料超出当前单次读取范围，可先提交相关段落。")


class WorkspaceReader:
    def __init__(self, token, fetch=_request, read_pdf=_pdf_pages, *, versioned=False, allowed_links=None):
        if not token or any(char.isspace() for char in token):
            raise ValueError("需要本人授权的 Google Workspace 只读访问令牌。")
        self.token = token
        self.fetch = fetch
        self.read_pdf = read_pdf
        self.versioned = versioned
        self.allowed_urls = None if allowed_links is None else frozenset(
            material_link(link, versioned=versioned)[2] for link in allowed_links
        )

    def _json(self, host, path):
        return json.loads(self.fetch(host, path, self.token))

    def read(self, content):
        kind, identifier, url, sheet_id = material_link(content, versioned=self.versioned)
        if self.allowed_urls is not None and url not in self.allowed_urls:
            raise MaterialError("这条链接不在本次联调指定的测试文件范围内。", reason="outside_scope")
        metadata = self._metadata(identifier) if self.versioned else None
        try:
            if kind == "doc":
                title, entries = self._doc(identifier, url)
            elif kind == "sheet":
                title, entries = self._sheet(identifier, sheet_id, url)
            elif kind == "mail":
                title, entries = self._mail(identifier)
            else:
                title, entries = self._pdf(identifier, url, metadata)
        except MaterialError:
            raise
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            raise MaterialError("这份材料的返回格式无法读取。") from None
        if metadata and self._metadata(identifier)["version"] != metadata["version"]:
            raise MaterialError("读取期间文件发生了变化，请重发链接读取新版本。", reason="changed")
        records = []
        for anchor, text, author, date, *location in entries:
            if text and text.strip():
                entry = {"anchor": anchor, "text": text.strip(), "author": author, "source_at": date}
                if metadata:
                    entry.update(source_at=metadata.get("modifiedTime"), url=location[0])
                records.append(entry)
        entries = records
        _validate_entries(entries)
        return {"kind": kind, "title": title, "url": url, "entries": entries}

    def _metadata(self, identifier):
        path = f"/drive/v3/files/{identifier}?fields=name,mimeType,modifiedTime,version,trashed&supportsAllDrives=true"
        try:
            metadata = self._json("www.googleapis.com", path)
            if metadata.get("trashed"):
                raise MaterialError("这份材料已移到回收站。", reason="inaccessible")
            if not isinstance(metadata.get("version"), str) or not metadata["version"].isdigit():
                raise ValueError
            if (stamp := metadata.get("modifiedTime")) and not datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo:
                raise ValueError
            return metadata
        except MaterialError:
            raise
        except (AttributeError, TypeError, ValueError):
            raise MaterialError("无法核对这份材料的 Google 版本。") from None

    def _doc(self, identifier, url):
        path = f"/v1/documents/{identifier}?includeTabsContent=true"
        if self.versioned:
            path += "&suggestionsViewMode=PREVIEW_WITHOUT_SUGGESTIONS"
        doc = self._json("docs.googleapis.com", path)
        tabs = list(_tabs(doc.get("tabs", [])))
        bodies = [(tab.get("tabProperties", {}), tab["documentTab"]["body"]) for tab in tabs]
        if not bodies:
            bodies = [({}, doc["body"])]
        entries = []
        for properties, body in bodies:
            label, tab_id = properties.get("title"), properties.get("tabId")
            location = f"{url}?tab={quote(tab_id, safe='')}" if tab_id else url
            entries.extend((f"{label + ' · ' if label else ''}段落 {i}", text, None, None, location)
                           for i, text in enumerate(_paragraphs(body), 1))
        return doc["title"], entries

    def _sheet(self, identifier, sheet_id, url):
        path = f"/v4/spreadsheets/{identifier}"
        query = urlencode({"fields": "properties(title),sheets(properties(sheetId,title,gridProperties))"})
        data = self._json("sheets.googleapis.com", f"{path}?{query}")
        sheets = [item["properties"] for item in data["sheets"] if "gridProperties" in item["properties"]]
        if sheet_id is not None:
            sheets = [item for item in sheets if str(item["sheetId"]) == sheet_id]
        if not sheets or len(sheets) > 5:
            raise MaterialError("请发送指定表格页签的链接。")
        entries = []
        for sheet in sheets:
            name = sheet["title"]
            quoted_title = name.replace("'", "''")
            cell_range = quote(f"'{quoted_title}'", safe="")
            values_path = f"{path}/values/{cell_range}"
            if self.versioned:
                values_path += "?valueRenderOption=FORMATTED_VALUE"
            values = self._json("sheets.googleapis.com", values_path).get("values", [])
            for index, row in enumerate(values, 1):
                if not row or not any(str(cell).strip() for cell in row):
                    continue
                location = f"{url}&range=A{index}:{_column(len(row))}{index}"
                entries.append((f"{name} · 第 {index} 行", " | ".join(str(v) for v in row), None, None, location))
        return data["properties"]["title"], entries

    def _mail(self, identifier):
        thread = self._json("gmail.googleapis.com", f"/gmail/v1/users/me/threads/{identifier}?format=full")
        entries, title = [], "Gmail 线程"
        for index, message in enumerate(thread["messages"], 1):
            payload = message["payload"]
            headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
            title = headers.get("subject") or title
            parts = list(_mail_parts(payload))
            plain = [content for mime, content in parts if mime == "text/plain"]
            html = [content for mime, content in parts if mime == "text/html"]
            date = datetime.fromtimestamp(int(message["internalDate"]) / 1000, timezone.utc).isoformat()
            display_name, _ = parseaddr(headers.get("from", ""))
            entries.append((f"邮件 {index}", "\n\n".join(plain or html), display_name or None, date))
        return title, entries

    def _pdf(self, identifier, url, metadata=None):
        path = f"/drive/v3/files/{identifier}"
        if metadata is None:
            metadata = self._json("www.googleapis.com", path + "?fields=name,mimeType,modifiedTime&supportsAllDrives=true")
        if metadata.get("mimeType") != "application/pdf":
            raise MaterialError("这条 Drive 链接目前只支持 PDF 文件。")
        body = self.fetch("www.googleapis.com", path + "?alt=media&supportsAllDrives=true", self.token)
        entries = [(f"第 {i} 页", text, None, None, f"{url}#page={i}") for i, text in enumerate(self.read_pdf(body), 1)]
        return metadata["name"], entries


def _column(number):
    letters = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters
