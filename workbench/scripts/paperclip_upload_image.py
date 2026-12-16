#!/usr/bin/env python3
"""轻量上传本地图片到 Paperclip 资产库，并输出可直接嵌入评论/对话的 Markdown。

使用 Paperclip 原生接口 `POST /api/companies/:companyId/assets/images`（以及可选的
工单附件接口），无需改动前端代码即可在 Paperclip 工单评论与 Agent 对话中直接渲染图片。

典型用法：
    paperclip-upload-image /path/to/view.png --caption "俯视白模总览"
    paperclip-upload-image a.png b.jpg --issue YUA-15 --attach
    paperclip-upload-image a.png --json
"""

import argparse
import json
import mimetypes
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request
import uuid

DEFAULT_API_URL = "http://127.0.0.1:3100/api"
DEFAULT_COMPANY_ID = "<company-id>"


def normalize_api_url(api_url: str) -> str:
    """规范化 Paperclip API 基地址，确保以 /api 结尾且无尾部斜杠。"""
    cleaned = api_url.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_API_URL
    if not cleaned.endswith("/api"):
        cleaned = f"{cleaned}/api"
    return cleaned


def authorization_header() -> Optional[str]:
    """读取 Paperclip Bearer 鉴权头（优先 PAPERCLIP_CURL_CONFIG，其次 PAPERCLIP_API_KEY）。"""
    config = os.environ.get("PAPERCLIP_CURL_CONFIG")
    if config:
        try:
            for line in Path(config).read_text().splitlines():
                text = line.strip()
                if text.startswith("header") and "=" in text:
                    value = text.split("=", 1)[1].strip().strip('"').strip("'")
                    if ":" in value:
                        name, token = value.split(":", 1)
                        if name.strip().lower() == "authorization" and token.strip():
                            return token.strip()
        except OSError:
            pass
    key = os.environ.get("PAPERCLIP_API_KEY", "").strip()
    if key:
        return f"Bearer {key}"
    return None


def _encode_multipart(
    fields: Dict[str, str],
    file_field: str,
    filename: str,
    content_type: str,
    data: bytes,
) -> Tuple[str, bytes]:
    """使用标准库构造 RFC 7578 multipart/form-data 请求体。"""
    boundary = f"----PaperclipUpload{uuid.uuid4().hex}"
    chunks: List[bytes] = []
    for key, val in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n{val}\r\n'.encode("utf-8")
        )
    safe_name = filename.replace('"', "_")
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        (
            f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _guess_content_type(path: Path) -> str:
    """推断图片 MIME 类型。"""
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed:
        return guessed
    ext = path.suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".svg": "image/svg+xml",
    }.get(ext, "application/octet-stream")


def upload_image(
    image_path: Path,
    *,
    api_url: str = DEFAULT_API_URL,
    company_id: str = DEFAULT_COMPANY_ID,
    namespace: str = "general",
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """上传单张本地图片到 Paperclip 资产库，绕过环境代理。

    Args:
        image_path: 本地图片文件路径。
        api_url: Paperclip API 基地址。
        company_id: Paperclip 公司 UUID。
        namespace: 资产命名空间（如 general 或 issues/<issue-id>）。
        timeout: 上传超时秒数。

    Returns:
        服务端返回的 JSON 字典（含 assetId 与 contentPath）。
    """
    if not image_path.is_file():
        raise FileNotFoundError(f"Image file not found: {image_path}")
    raw = image_path.read_bytes()
    content_type = _guess_content_type(image_path)
    header_ct, body = _encode_multipart(
        {"namespace": namespace},
        "file",
        image_path.name,
        content_type,
        raw,
    )
    url = f"{normalize_api_url(api_url)}/companies/{company_id}/assets/images"
    headers = {"Content-Type": header_ct}
    auth = authorization_header()
    if auth:
        headers["Authorization"] = auth
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def main(argv: Optional[Sequence[str]] = None) -> None:
    """命令行入口：批量上传图片并打印 Markdown 或 JSON 结果。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path, help="待上传的本地图片文件列表")
    parser.add_argument("--caption", help="单图自定义图注（多图时默认使用文件名）")
    parser.add_argument(
        "--issue",
        default=os.environ.get("PAPERCLIP_TASK_ID"),
        help="关联工单 ID（用于设置 assets 命名空间 issues/<id>）",
    )
    parser.add_argument(
        "--company-id",
        default=os.environ.get("PAPERCLIP_COMPANY_ID", DEFAULT_COMPANY_ID),
        help="Paperclip 公司 UUID",
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get("PAPERCLIP_API_URL", DEFAULT_API_URL),
        help="Paperclip API 地址",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 数组形式输出上传元数据")
    args = parser.parse_args(argv)

    namespace = f"issues/{args.issue}" if args.issue else "general"
    results: List[Dict[str, Any]] = []
    for path in args.files:
        try:
            meta = upload_image(
                path,
                api_url=args.api_url,
                company_id=args.company_id,
                namespace=namespace,
            )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            print(f"ERROR uploading {path}: HTTP {exc.code}: {err_body}", file=sys.stderr)
            raise SystemExit(1)
        caption = args.caption if (args.caption and len(args.files) == 1) else path.stem
        content_path = meta["contentPath"]
        meta["markdown"] = f"![{caption}]({content_path})"
        results.append(meta)

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for item in results:
            print(item["markdown"])


if __name__ == "__main__":
    main()
