import logging

import trafilatura

from src.chat.tool_src.tool_base import BaseTool
from src.tools.http import FetchError, decode_text, fetch_limited

log = logging.getLogger(__name__)

_MAX_DOWNLOAD = 8 * 1024 * 1024


class WebPageContextTool(BaseTool):
    @property
    def name(self):
        return "webpage_context"

    @property
    def description(self):
        return (
            """
            当出现https、http链接需要查看时，提供url，返回网页内的内容。
            回复时记得引用对应的URL。
            **特别的，当你需要浏览github上某个文件，请转换为:`https://raw.githubusercontent.com/.../file.example`格式**
            <Tool_Think>
            1.禁止使用捏造或自己构造的URL，必须是上下文中包含的或网络查找后的合理URL
            2.调用后必须优先解析http状态码，若非200则根据任务要求判断是否中止当前任务并承认任务失败。
            3.若抓取成功的网页内容包含‘Enable JavaScript’、‘CAPTCHA’或仅有大量CSS/JS代码而无实质文本，需判定为抓取失败。
            </Tool_Think>
            """
        )

    @property
    def parameters(self):
        return {
            "url": {
                "type": "STRING",
                "description": "需要抓取的网页 URL",
            },
            "max_length": {
                "type": "INTEGER",
                "description": "返回的最大字符数（默认 5000）最大20000",
            },
        }

    @property
    def required_parameters(self):
        return ["url"]

    @property
    def concurrent_safe(self):
        return True

    async def execute(self, url: str, max_length: int = 5000, **kwargs) -> dict:
        max_length = max(1, min(max_length, 20000))
        try:
            result = await fetch_limited(
                url,
                max_bytes=_MAX_DOWNLOAD,
                timeout=60.0,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    )
                },
            )
        except FetchError as exc:
            log.warning(
                "WebPageContext fetch failed status=%s",
                exc.status,
                extra={"event": "webpage_fetch_failed"},
            )
            return {
                "results": [],
                "error": exc.message,
                "notice": f"抓取失败: {exc.message}",
            }
        raw_html = decode_text(result)
        cleaned = trafilatura.extract(
            raw_html,
            include_comments=False,
            include_tables=True,
            favor_precision=True,
            deduplicate=True,
        )
        cleaned = cleaned.strip() if cleaned else ""
        fallback = None
        if not cleaned:
            if raw_html:
                cleaned = raw_html[:max_length]
                fallback = "raw_html"
            else:
                cleaned = "页面内容为空"
        if len(cleaned) > max_length:
            cleaned = cleaned[:max_length] + "..."
        return {
            "results": [
                {
                    "url": result.final_url,
                    "content": cleaned,
                    "length": len(cleaned),
                    "fallback": fallback,
                }
            ]
        }
