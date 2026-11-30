# -*- coding: utf-8 -*-
"""
AI客户端封装
支持多种AI后端
"""
import ast
import json
import logging
import re
import time
from typing import Optional

from openai import OpenAI
from settings_module import get_settings

logger = logging.getLogger("autoslide")


class AIClient:
    """AI客户端封装"""

    # 整套大纲是一次非流式请求（max_tokens 最高 8192），服务端生成完成前不返回任何字节，
    # 读超时过短（旧值 30s）会让页数较多的 PPT 反复超时失败
    DEFAULT_TIMEOUT = 120.0

    def __init__(self, config: Optional[dict] = None, max_retries: Optional[int] = None,
                 timeout: float = DEFAULT_TIMEOUT):
        """
        config:      覆盖已保存的 AI 配置（如设置页"测试连接"用界面上尚未保存的值）。
        max_retries: 覆盖默认重试次数；测试连接传 0，避免界面等待过久。
        """
        self.settings = get_settings()
        self._override = dict(config) if config else None
        self._timeout = timeout
        if max_retries is not None:
            self.MAX_RETRIES = max_retries
        self.client: Optional[OpenAI] = None
        self._connect()

    def _config(self) -> dict:
        """当前生效的 AI 配置：显式覆盖优先，其余项取已保存值。"""
        base = self.settings.get_ai_config()
        return {**base, **self._override} if self._override else base

    def _connect(self):
        """连接到AI服务"""
        config = self._config()
        provider = config.get("provider", "openai")
        api_key = config.get("api_key", "")
        base_url = config.get("base_url", "")

        if not api_key:
            raise ValueError("请先配置API Key")

        try:
            # 直接传 float 总超时（秒），避免显式依赖 httpx（不同环境可能是 httpx2）
            timeout = self._timeout

            if provider == "openai":
                self.client = OpenAI(
                    api_key=api_key,
                    base_url=base_url or "https://api.openai.com/v1",
                    timeout=timeout,
                )
            elif provider == "azure":
                from openai import AzureOpenAI
                self.client = AzureOpenAI(
                    api_key=api_key,
                    base_url=base_url,
                    api_version="2024-02-01",
                    timeout=timeout,
                )
            else:
                # 自定义/OpenAI兼容
                self.client = OpenAI(
                    api_key=api_key,
                    base_url=base_url or "https://api.openai.com/v1",
                    timeout=timeout,
                )
        except Exception as e:
            raise ConnectionError(f"连接AI服务失败: {e}") from e

    def chat(
        self,
        messages: list,
        model: Optional[str] = None,
        stream: bool = False,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[dict] = None,
    ) -> str:
        """发送聊天请求"""
        if not self.client:
            self._connect()

        config = self._config()
        model = model or config.get("model", "gpt-4o")
        temperature = temperature if temperature is not None else config.get("temperature", 0.7)
        max_tokens = max_tokens or config.get("max_tokens", 4096)

        try:
            if stream:
                return self._stream_chat(messages, model, temperature, max_tokens)
            return self._with_retry(
                lambda: self._chat(messages, model, temperature, max_tokens, response_format)
            )
        except Exception as e:
            raise RuntimeError(f"AI调用失败: {e}") from e

    # 可重试的临时性故障：限流/超时/连接中断/服务端 5xx；401/400 等确定性错误不重试
    MAX_RETRIES = 2
    RETRY_BASE_DELAY = 1.5

    @classmethod
    def _is_retryable(cls, exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if isinstance(status, int):
            return status in (408, 409, 429) or status >= 500
        name = type(exc).__name__
        return name in ("APITimeoutError", "APIConnectionError", "RateLimitError",
                        "InternalServerError", "TimeoutError", "ConnectionError")

    def _with_retry(self, func):
        """指数退避重试临时性错误，确定性错误立即抛出。"""
        delay = self.RETRY_BASE_DELAY
        for attempt in range(self.MAX_RETRIES + 1):
            try:
                return func()
            except Exception as e:
                if attempt >= self.MAX_RETRIES or not self._is_retryable(e):
                    raise
                logger.warning("AI 请求失败（第%d次），%.1fs 后重试: %s", attempt + 1, delay, e)
                time.sleep(delay)
                delay *= 2

    def _chat(self, messages, model, temperature, max_tokens, response_format=None) -> str:
        """非流式聊天"""
        kwargs = dict(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if response_format:
            kwargs["response_format"] = response_format
        response = self.client.chat.completions.create(**kwargs)
        if not response.choices:
            raise ValueError("AI返回为空（choices 为空）")
        return response.choices[0].message.content or ""

    def _stream_chat(
        self, messages, model, temperature, max_tokens
    ):
        """流式聊天"""
        stream = self.client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
        )
        for chunk in stream:
            # 部分兼容服务会发送 choices 为空的心跳/用量 chunk
            if not chunk.choices:
                continue
            content = chunk.choices[0].delta.content
            if content:
                yield content

    def generate_json(
        self,
        prompt: str,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> dict:
        """生成JSON格式输出（JSON mode 优先，坏JSON自动修复兜底）"""
        messages = [
            {
                "role": "system",
                "content": (
                    "你是一个专业的演示文稿策划助手。"
                    "请输出严格合法的JSON（键值对之间用英文逗号分隔，字符串用双引号包裹，"
                    "数组元素之间用逗号分隔，不要输出JSON以外的任何说明文字）。"
                ),
            },
            {"role": "user", "content": prompt},
        ]

        # 优先尝试 JSON mode（治本：约束模型只输出合法 JSON）；模型不支持时回退普通模式
        last_error = None
        for use_json_mode in (True, False):
            try:
                kwargs = {"model": model}
                if max_tokens:
                    kwargs["max_tokens"] = max_tokens
                if use_json_mode:
                    kwargs["response_format"] = {"type": "json_object"}
                response = self.chat(messages, **kwargs)
                return self._extract_json(response)
            except Exception as e:
                last_error = e
                # 仅"模型不支持 JSON mode / 返回内容无法解析"值得回退普通模式；
                # 鉴权失败、模型不存在、已重试仍超时/限流等换模式也不会好，直接抛出避免白等一轮
                if self._is_fatal(e):
                    break
        raise RuntimeError(f"JSON生成失败: {last_error}")

    @classmethod
    def _is_fatal(cls, exc: Exception) -> bool:
        """换请求模式重试也无意义的错误（chat() 会把原异常包在 __cause__ 里）。"""
        cause = exc.__cause__ or exc
        status = getattr(cause, "status_code", None)
        if isinstance(status, int) and status in (401, 403, 404):
            return True
        return cls._is_retryable(cause)  # 临时性故障已在 _with_retry 中耗尽重试

    def _extract_json(self, text: str) -> dict:
        """从响应中提取JSON（多层容错，兼容LLM生成的坏JSON）"""
        if not text or not text.strip():
            raise ValueError("AI返回内容为空")

        original = text

        # 1. 提取代码块中的JSON
        code_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?\s*```", text, re.DOTALL)
        if code_match:
            text = code_match.group(1)

        # 2. 截取第一个 { 或 [ 到最后一个 } 或 ]（去掉前后多余说明文字）
        start_obj = text.find("{")
        start_arr = text.find("[")
        starts = [x for x in (start_obj, start_arr) if x != -1]
        ends = [x for x in (text.rfind("}"), text.rfind("]")) if x != -1]
        if starts and ends:
            start = min(starts)
            end = max(ends)
            if end > start:
                text = text[start : end + 1]

        # 3. 逐层尝试解析（最后一层：输出被 max_tokens 截断时，保留已完整的部分）
        candidates = [text, self._repair_json(text)]
        recovered = self._recover_truncated_json(text)
        if recovered:
            candidates += [recovered, self._repair_json(recovered)]

        for cand in candidates:
            if not cand:
                continue
            # 直接解析
            try:
                result = json.loads(cand)
                if isinstance(result, dict):
                    return result
                if isinstance(result, list):
                    # 模型直接返回幻灯片数组时包装为统一结构
                    return {"slides": result}
            except (json.JSONDecodeError, ValueError):
                pass
            # ast.literal_eval 兜底（兼容单引号、Python 风格字典）
            try:
                result = ast.literal_eval(cand)
                if isinstance(result, dict):
                    return result
                if isinstance(result, list):
                    return {"slides": result}
            except (ValueError, SyntaxError, TypeError):
                pass

        raise ValueError(f"无法解析AI返回的JSON: {original[:300]}...")

    @staticmethod
    def _recover_truncated_json(text: str) -> str:
        """输出被 max_tokens 截断时的恢复：保留最后一个"完整的最外层元素"，补齐括号。

        页数较多时整套大纲可能超出输出上限，JSON 在某页中间被截断；与其整体失败，
        不如保留已完整的页（缺页由上层续写补齐）。无法恢复返回空串。
        """
        stack = []          # 当前未闭合的 { [
        in_string = False
        escape = False
        best = None         # (剩余栈深度, 位置, 栈快照)：栈最浅的最后一个闭合点
        for i, ch in enumerate(text):
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch in "{[":
                stack.append(ch)
            elif ch in "}]":
                if not stack:
                    return ""
                stack.pop()
                if best is None or len(stack) <= best[0]:
                    best = (len(stack), i, list(stack))
        if best is None or not best[2]:
            return ""  # 没有闭合点，或本来就是完整 JSON（无需补齐）
        _, pos, open_stack = best
        head = text[: pos + 1].rstrip().rstrip(",")
        closers = "".join("}" if o == "{" else "]" for o in reversed(open_stack))
        return head + closers

    def _repair_json(self, text: str) -> str:
        """修复LLM生成坏JSON的常见问题：注释、尾逗号、缺失逗号"""
        text = self._strip_comments(text)
        # 尾逗号：{"a":1,} 或 [1,2,]
        text = re.sub(r",\s*([}\]])", r"\1", text)
        # 缺失逗号（状态机，正确区分字符串内外与键值）
        text = self._fix_missing_commas(text)
        return text

    def _strip_comments(self, text: str) -> str:
        """移除 JSON 中的注释（//、#、块注释），不误伤字符串内容"""
        out = []
        in_string = False
        escape = False
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if in_string:
                out.append(ch)
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                i += 1
                continue
            if ch == '"':
                out.append(ch)
                in_string = True
                i += 1
                continue
            # 字符串外
            if ch == "/" and i + 1 < n and text[i + 1] == "/":
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if ch == "/" and i + 1 < n and text[i + 1] == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
                continue
            if ch == "#":
                while i < n and text[i] != "\n":
                    i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    def _fix_missing_commas(self, text: str) -> str:
        """修复JSON中缺失的逗号（值结束后紧跟下一个元素却无逗号）"""
        out = []
        in_string = False
        escape = False
        i = 0
        n = len(text)

        def _next_non_space(idx):
            while idx < n and text[idx] in " \t\n\r":
                idx += 1
            return idx

        while i < n:
            ch = text[i]

            if in_string:
                out.append(ch)
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                    # 字符串结束：若它是"值"（后面不是冒号），且后紧跟新值则补逗号
                    j = _next_non_space(i + 1)
                    if j < n and (text[j] in "\"{[tfn-" or text[j].isdigit()):
                        out.append(",")
                i += 1
                continue

            if ch == '"':
                out.append(ch)
                in_string = True
                i += 1
                continue

            # 字符串外
            if ch in "}]":
                out.append(ch)
                j = _next_non_space(i + 1)
                if j < n and (text[j] in "\"{[tfn-" or text[j].isdigit()):
                    out.append(",")
                i += 1
                continue

            # true/false/null 结束
            if ch in "tfn":
                word = None
                if text[i : i + 4] == "true":
                    word = "true"
                elif text[i : i + 5] == "false":
                    word = "false"
                elif text[i : i + 4] == "null":
                    word = "null"
                if word:
                    out.append(word)
                    i += len(word)
                    j = _next_non_space(i)
                    if j < n and (text[j] in "\"{[tfn-" or text[j].isdigit()):
                        out.append(",")
                    continue

            # 数字结束
            if ch.isdigit():
                out.append(ch)
                i += 1
                while i < n and (text[i].isdigit() or text[i] in ".eE+-"):
                    out.append(text[i])
                    i += 1
                j = _next_non_space(i)
                if j < n and (text[j] in "\"{[tfn-" or text[j].isdigit()):
                    out.append(",")
                continue

            out.append(ch)
            i += 1

        return "".join(out)
