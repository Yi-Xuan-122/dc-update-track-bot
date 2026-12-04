import httpx
import json
import logging
from src.chat.tool_src.tool_base import BaseTool
from src.config import get_config
from src.core.diagnostics import exception_chain_types

log = logging.getLogger(__name__)

ALLOWED_ENGINES = {
    "duckduckgo",
    "wikipedia",
    "github",
    "stackoverflow",
    "reddit",
    "google",
}

class SearxngTool(BaseTool):
    @property
    def name(self):
        return "internet_search"

    @property
    def description(self):
        return (
            """
            在互联网上搜索信息或者验证某个事实。返回结果仅包含简短摘要和URL。
            回复时记得引用对应的URL。
            以下为搜索的一般思路:
            ```
            <Tool_Think>
            1.如果收到模糊的搜索查询，先通过搜索关键词进行全网搜索。
            2.若第一步未能搜索到符合要求的内容/摘要内容质量低，则开始联想:
             - 分析任务领域:?
             - 可能与任务相关联的站点(至少3个):
            3.尝试使用site:语法，结合第二步的站点进行定向检索。
            </Tool_Think>
            ```
            """
        )

    @property
    def parameters(self):
        return {
            "query": {
                "type": "STRING",
                "description": "搜索关键词"
            },
            "engines": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "可选。搜索引擎列表。可用引擎: duckduckgo, wikipedia, github, stackoverflow, reddit, google"
            },
            "time_range": {
                "type": "STRING",
                "description": "可选。时间范围: day, week, month, year。若不限时间则留空。"
            },
            "max_results": {
                "type": "INTEGER",
                "description": "最多返回的总结果数（5-20，默认 10）"
            }
        }

    @property
    def required_parameters(self):
        return ["query"]

    @property
    def concurrent_safe(self):
        return True

    async def execute(
        self,
        query: str,
        engines: list[str] | None = None,
        time_range: str = "",
        max_results: int = 10,
        **kwargs
    ) -> dict:
        log.info(
            "SearXNG search query_len=%s engines=%s",
            len(query),
            engines,
            extra={"event": "searxng_search"},
        )

        # ---------- 参数兜底 ----------
        max_results = max(5, min(max_results, 20))

        if not engines:
            engines = ["duckduckgo", "wikipedia"]

        engines = [e.lower().strip() for e in engines if e.lower().strip() in ALLOWED_ENGINES]
        if not engines:
            engines = ["duckduckgo"]

        params = {
            "q": query,
            "format": "json",
            "language": "zh-CN",
            "engines": ",".join(engines),
            "safesearch": 1,
        }

        if time_range in {"day", "week", "month", "year"}:
            params["time_range"] = time_range

        try:
            base_url = get_config().chat.searxng_url.strip()
            if not base_url:
                return {"error": "SEARXNG_URL 未配置", "results": []}
            async with httpx.AsyncClient(
                timeout=15.0, follow_redirects=False, trust_env=False
            ) as client:
                async with client.stream(
                    "GET", f"{base_url}/search", params=params
                ) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"status={resp.status_code}")
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 4 * 1024 * 1024:
                            raise RuntimeError("response_too_large")
                    data = json.loads(bytes(body).decode("utf-8"))

        except Exception as e:
            log.error(
                "SearXNG 请求失败 type=%s chain=%s",
                type(e).__name__,
                exception_chain_types(e),
                extra={
                    "event": "searxng_failed",
                    "exception_type": type(e).__name__,
                    "exception_chain": exception_chain_types(e),
                },
            )
            return {
                "error": "search_failed",
                "results": []
            }

        raw_results = data.get("results") or data.get("content", {}).get("results") or []
        if not raw_results:
            return {
                "query": query,
                "results": []
            }
        compact_results = []
        for item in raw_results:
            if len(compact_results) >= max_results:
                break

            snippet = (item.get("content") or item.get("snippet") or "").strip()
            snippet = snippet.replace("\n", " ").replace("\r", " ")

            if len(snippet) > 500:
                snippet = snippet[:500] + "..."
            else:
                # 不够的话，用原长度全部保留
                snippet = snippet

            compact_results.append({
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "engine": item.get("engine", "unknown"),
                "snippet": snippet,
            })
        
        return {
            "query": query,
            "engines_used": engines,
            "time_range": time_range or "不限",
            "results": compact_results
        }
