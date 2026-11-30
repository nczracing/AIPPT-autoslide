# -*- coding: utf-8 -*-
"""
大纲生成器
调用AI生成PPT大纲
"""
import logging
import random

from settings_module import get_settings, Presentation, Slide
from core.prompt_builder import PromptBuilder
from core.ai_client import AIClient

logger = logging.getLogger("autoslide")


class OutlineGenerator:
    """大纲生成器"""

    def __init__(self):
        self.settings = get_settings()
        self.prompt_builder = PromptBuilder()
        self.ai_client = AIClient()

    def generate(
        self,
        topic: str,
        page_count: int = 10,
        language: str = "zh",
        style: str = "Business",
        references: str = "",
        context: str = "",
        should_stop=None,
    ) -> Presentation:
        """生成演示文稿大纲

        references: 用户提供的参考文献文本（每行一条）。会注入 Prompt 让正文基于
        这些文献撰写，并在末尾统一追加一页「参考文献」。
        context: 用户提供的参考资料/背景材料（自由文本），仅用于让 AI 更好理解
        内容侧重点，不追加额外页面。
        """
        # 构建Prompt
        prompt = self.prompt_builder.build_outline_prompt(
            topic=topic,
            page_count=page_count,
            language=language,
            style=style,
            references=references,
            context=context,
        )

        # 调用AI（富文本内容更长，放宽 max_tokens，避免正文被截断）
        result = self.ai_client.generate_json(prompt, max_tokens=8192)

        # 解析结果
        slides_data = result.get("slides", [])
        if not isinstance(slides_data, list):
            slides_data = []
        # 过滤非 dict 的脏数据（模型偶尔夹杂字符串/null）
        slides_data = [s for s in slides_data if isinstance(s, dict)]
        if not slides_data:
            raise ValueError("AI未返回有效的大纲内容")

        # 页数多时首轮输出会触到 max_tokens 被截断：按批续写补齐缺失页
        slides_data = self._complete_slides(
            slides_data, topic, page_count, language, style, references, context,
            should_stop=should_stop,
        )

        # 构建Presentation对象
        theme = {
            "Business": "business",
            "Academic": "academic",
            "Creative": "creative",
            "Tech": "tech",
            "Vibrant": "vibrant",
        }.get(style, "business")
        presentation = Presentation(
            title=topic,
            theme=theme,
            language=language,
        )

        for index, slide_data in enumerate(slides_data, 1):
            slide = Slide(
                page=0,  # add_slide 会按顺序重排页码
                title=self._as_text(slide_data.get("title")),
                points=self._as_point_list(slide_data.get("points")),
                detail=self._as_text(slide_data.get("detail")),
                notes=self._as_text(slide_data.get("notes")),
                layout=self._as_text(slide_data.get("layout")) or "title_content",
                image_prompt=self._as_text(slide_data.get("image_prompt")),
            )
            # 插图布局：优先采用 AI 按内容语义的选择，非法值回退确定性轮换
            if slide.image_prompt and slide.layout != "title_slide":
                slide.image_layout = self._normalize_image_layout(
                    slide_data.get("image_layout"), index
                )
            else:
                slide.image_layout = "right"
            presentation.add_slide(slide)

        # 追加「参考文献」页（用户提供了参考文献时）
        ref_items = self._parse_references(references)
        if ref_items:
            presentation.add_slide(
                Slide(
                    page=len(presentation.slides) + 1,
                    title="参考文献" if language == "zh" else "References",
                    points=ref_items,
                    detail="",
                    notes="",
                    layout="references",
                    image_prompt="",
                )
            )

        return presentation

    VALID_IMAGE_LAYOUTS = ("right", "left", "top", "bottom", "fullscreen")

    # 续写补页：每批最多请求页数（保证单批输出不触顶）、最多补几轮、可容忍的缺页数
    CONTINUATION_BATCH = 10
    MAX_CONTINUATIONS = 6
    SHORTFALL_TOLERANCE = 1  # 少 1 页视为模型的小偏差，不再续写（避免在"谢谢"页后多出一页）

    def _complete_slides(self, slides_data, topic, page_count, language, style,
                         references="", context="", should_stop=None):
        """返回补齐后的页面数据列表；续写失败只记录日志，保留已有页面而不是整体失败。"""
        slides_data = list(slides_data)
        rounds = 0
        while (page_count - len(slides_data) > self.SHORTFALL_TOLERANCE
               and rounds < self.MAX_CONTINUATIONS):
            if should_stop and should_stop():
                logger.info("用户已取消，停止续写")  # 每轮都是可能长达数分钟的阻塞请求
                break
            rounds += 1
            start = len(slides_data) + 1
            remaining = page_count - len(slides_data)
            # 剩余页数仅比一批多 1 页时合并成最后一批，否则会留下 1 页零头、整套缺结尾页
            count = remaining if remaining <= self.CONTINUATION_BATCH + 1 else self.CONTINUATION_BATCH
            titles = [self._as_text(s.get("title")) for s in slides_data]
            logger.warning("AI 仅返回 %d/%d 页，续写第 %d-%d 页（第 %d 轮）",
                           len(slides_data), page_count, start, start + count - 1, rounds)
            prompt = self.prompt_builder.build_continuation_prompt(
                topic, page_count, language, style, titles, start, count,
                references=references, context=context,
            )
            try:
                more = self.ai_client.generate_json(prompt, max_tokens=8192)
            except Exception as e:
                logger.warning("续写失败，保留已生成的 %d 页: %s", len(slides_data), e)
                break
            extra = more.get("slides", []) if isinstance(more, dict) else []
            seen = {t for t in titles if t}
            fresh = []
            for s in extra if isinstance(extra, list) else []:
                if not isinstance(s, dict):
                    continue
                title = self._as_text(s.get("title"))
                if title and title in seen:
                    continue  # 模型重复了已有页面
                seen.add(title)
                fresh.append(s)
            if not fresh:
                break
            slides_data.extend(fresh[:count])
        return slides_data

    @staticmethod
    def _as_text(value) -> str:
        """把 AI 返回的任意值安全转为去首尾空白的字符串（None → ""）。"""
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return "\n".join(str(v).strip() for v in value if str(v).strip())
        return str(value).strip()

    @classmethod
    def _as_point_list(cls, value) -> list:
        """规范化要点：接受 list / 以换行分隔的字符串；过滤空项并转为字符串。"""
        if value is None:
            return []
        if isinstance(value, str):
            value = value.splitlines()
        if not isinstance(value, (list, tuple)):
            return []
        points = []
        for item in value:
            text = cls._as_text(item)
            if text:
                points.append(text)
        return points

    @classmethod
    def _normalize_image_layout(cls, value, page: int = 0) -> str:
        """校验 AI 返回的插图布局；非法/缺失时按页码确定性轮换回退。

        轮换序列 (right, left, top, bottom) 保证版式多样性且同内容可复现。
        """
        if isinstance(value, str) and value.strip().lower() in cls.VALID_IMAGE_LAYOUTS:
            return value.strip().lower()
        if value:
            logger.warning(
                "AI 返回非法 image_layout '%s'（第%s页），回退轮换选择", value, page
            )
        rng = random.Random(page)
        return rng.choice(("right", "left", "top", "bottom"))

    @staticmethod
    def _parse_references(references: str):
        """解析参考文献文本为条目列表（按行拆分，去空行）。"""
        refs = (references or "").strip()
        if not refs:
            return []
        items = []
        for line in refs.splitlines():
            line = line.strip()
            if line:
                items.append(line)
        return items
