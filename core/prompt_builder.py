# -*- coding: utf-8 -*-
"""
Prompt构建器
负责生成调用AI的提示词
"""
import re


class PromptBuilder:
    """Prompt构建器"""

    # 用户输入的长度上限，防止超长材料撑爆 Prompt / 稀释有效信息
    # 参考资料注入上限：与 doc_parser.MAX_FILE_CHARS(单文件 12000) 对齐，
    # 否则用户上传的资料会被过度截断
    MAX_CONTEXT_CHARS = 12000
    MAX_REFERENCES_CHARS = 2000

    OUTLINE_PROMPT_TEMPLATE = """You are a professional presentation content creator. Create rich, substantive PPT content for the following topic.

Topic: {topic}
Pages: {page_count}
Language: {language}
Style: {style}

{references_block}

{context_block}

IMPORTANT — Output language: if Language is "zh", write ALL text fields (title, points, detail, notes) in Simplified Chinese; if "en", write in English. The "image_prompt" field must ALWAYS be in English.

Content quality requirements (this is the core value — do NOT output a bare outline):
1. Generate exactly {page_count} slides following a clear narrative arc: Cover -> Agenda -> Content sections (with a logical progression) -> Summary -> Thanks.
2. Every slide must contain these fields:
   - "title": a concise, specific slide title (no generic labels).
   - "points": 3-4 key points, each a short punchy phrase — this is the visual summary of the slide.
   - "detail": a substantive explanatory paragraph (about 80-180 字 — Chinese characters count as one each, English words also count as one) that actually explains the points with concrete facts, data, examples, mechanisms, or reasoning. Avoid empty filler and clichés; make each paragraph informative and specific to the topic.
   - "notes": speaker notes (30-80 characters) with delivery guidance for the presenter.
   - "layout": use "title_slide" for the cover, "title_content" for normal content slides, "two_content" only for comparison/contrast slides.
   - "image_layout": the illustration placement for this slide, chosen from "right" / "left" / "top" / "bottom" / "fullscreen". Decide by content semantics AND visual rhythm across the deck:
     * "right" or "left": default for most content slides — a supporting illustration beside the text; alternate them for variety.
     * "top" or "bottom": wide banner visuals — best for timelines, data trends, roadmaps, landscape scenes, process flows.
     * "fullscreen": immersive background — use sparingly (at most 1-2 slides per deck), ideal for section dividers or emotional/atmospheric slides; the text overlays a dark scrim on the image.
     * Do not repeat the same value more than twice in a row; keep the deck visually rhythmic.
   - "image_prompt": a vivid, detailed English prompt for a high-quality illustration, structured as: subject + scene + style + lighting + composition + quality tags (e.g. "A confident young software engineer standing at a crossroads with three glowing signposts labeled code, team and product, warm studio lighting, flat vector illustration with subtle gradients and soft shadows, clean balanced composition, high detail"). Be concrete and specific — name objects, colors, mood and perspective; prefer informative, well-composed, information-rich visuals over minimal icons. Provide it for content slides where a visual genuinely adds value; leave it as an empty string "" for the cover, agenda, summary, thanks slides, and any text-heavy slide where an illustration would be redundant.
3. Be accurate and specific — cite real concepts, numbers, or examples appropriate to the topic. Tailor depth to the audience implied by the topic.
4. When reference material or context is provided above, stay FAITHFUL to it: use its facts, figures, and viewpoints, and do not invent claims that contradict it. If the material is incomplete for a slide, fill gaps with general accurate knowledge only, clearly in the source's spirit.
5. Keep the JSON valid: use double quotes, separate keys/values and array items with commas, no trailing commas, no comments.

Output ONLY valid JSON in the following shape:
{{
  "slides": [
    {{
      "page": 1,
      "title": "Slide Title",
      "points": ["Key point 1", "Key point 2", "Key point 3"],
      "detail": "A substantive paragraph explaining the points with concrete facts or examples.",
      "notes": "Delivery guidance for the speaker.",
      "layout": "title_content",
      "image_layout": "right",
      "image_prompt": "English description of an illustration for this slide"
    }}
  ]
}}"""

    CONTINUE_PROMPT_TEMPLATE = """You are continuing a presentation that was only partially generated. Write ONLY the missing slides, in exactly the same JSON shape and quality standard as the earlier slides.

Topic: {topic}
Total pages in the final deck: {page_count}
Language: {language}
Style: {style}

Slides already written (titles, in order):
{existing_titles}

{references_block}

{context_block}

Write slides {start_page} to {end_page} (exactly {count} slides), continuing the narrative naturally from the last written slide without repeating any existing title or content.
{ending_hint}
Rules (same as before):
- Output language: if Language is "zh", write all text fields (title, points, detail, notes) in Simplified Chinese; if "en", write in English. "image_prompt" must ALWAYS be in English.
- Every slide has: "title", "points" (3-4 short phrases), "detail" (substantive paragraph, about 80-180 字/words), "notes" (30-80 characters), "layout" ("title_content" normally, "two_content" only for comparisons), "image_layout" (one of "right"/"left"/"top"/"bottom"/"fullscreen"; vary it), "image_prompt" (vivid English illustration prompt, or "" when an illustration adds no value).
- Keep the JSON valid: double quotes, commas between keys and array items, no trailing commas, no comments.

Output ONLY valid JSON in the following shape:
{{
  "slides": [
    {{
      "page": {start_page},
      "title": "Slide Title",
      "points": ["Key point 1", "Key point 2", "Key point 3"],
      "detail": "A substantive paragraph.",
      "notes": "Delivery guidance for the speaker.",
      "layout": "title_content",
      "image_layout": "right",
      "image_prompt": "English description of an illustration for this slide"
    }}
  ]
}}"""

    CONTENT_PROMPT_TEMPLATE = """Please expand the following PPT outline into complete presentation content:

Outline:
{outline}

Requirements:
1. Keep each slide concise and powerful, suitable for presentation
2. Control points to 3-5 per slide, each point no more than 20 characters
3. Add appropriate speaker notes (30-50 characters each)
4. Maintain professional tone and coherence

Output complete content in JSON format."""

    SUMMARY_PROMPT_TEMPLATE = """Please generate a brief summary for the following content (max {max_length} characters):

{content}"""

    def build_outline_prompt(
        self,
        topic: str,
        page_count: int = 10,
        language: str = "zh",
        style: str = "Business",
        references: str = "",
        context: str = "",
    ) -> str:
        """构建大纲生成Prompt

        references: 用户提供的参考文献文本（每行一条），用于让内容严格基于这些文献
        并在正文中自然引用；同时提示无需额外生成参考文献页（由代码统一追加）。
        context: 用户提供的参考资料/背景材料（自由文本），用于让 AI 进一步理解
        用户想要的 PPT 内容（侧重点、素材、要点等）。
        """
        ref_block = self._build_references_block(references)
        context_block = self._build_context_block(context)

        # 用唯一占位符承载用户原文，避免 .format() 解析用户文本中的 { } 等字符
        prompt = self.OUTLINE_PROMPT_TEMPLATE.format(
            topic=topic,
            page_count=page_count,
            language=language,
            style=style,
            references_block="__REFERENCES_PLACEHOLDER__",
            context_block="__CONTEXT_PLACEHOLDER__",
        )
        prompt = prompt.replace("__REFERENCES_PLACEHOLDER__", ref_block)
        return prompt.replace("__CONTEXT_PLACEHOLDER__", context_block)

    def build_continuation_prompt(
        self,
        topic: str,
        page_count: int,
        language: str,
        style: str,
        existing_titles: list,
        start_page: int,
        count: int,
        references: str = "",
        context: str = "",
    ) -> str:
        """构建"续写缺失页"Prompt：页数多时首轮输出会被截断，按批补齐剩余页。"""
        end_page = start_page + count - 1
        if end_page >= page_count:
            ending_hint = ("These are the final slides of the deck: finish with a Summary slide "
                           "and a closing Thanks slide (the Thanks slide needs no illustration).")
        else:
            ending_hint = ("More slides will follow after these, so do NOT write the Summary or "
                           "Thanks slide yet.")
        titles = "\n".join(f"{i}. {t or '(untitled)'}" for i, t in enumerate(existing_titles, 1))
        # 与首轮一致用占位符承载用户原文，避免 .format() 解析其中的花括号
        prompt = self.CONTINUE_PROMPT_TEMPLATE.format(
            topic="__TOPIC__",
            page_count=page_count,
            language=language,
            style=style,
            existing_titles="__TITLES__",
            references_block="__REFERENCES_PLACEHOLDER__",
            context_block="__CONTEXT_PLACEHOLDER__",
            start_page=start_page,
            end_page=end_page,
            count=count,
            ending_hint=ending_hint,
        )
        return (
            prompt.replace("__TOPIC__", topic)
            .replace("__TITLES__", titles)
            .replace("__REFERENCES_PLACEHOLDER__", self._build_references_block(references))
            .replace("__CONTEXT_PLACEHOLDER__", self._build_context_block(context))
        )

    @staticmethod
    def _build_references_block(references: str) -> str:
        """构造参考文献约束段落；无参考文献时返回空串。

        增强引导：明确"自然引用+归因"的写法与"不虚构反证"的忠实度约束。
        """
        refs = (references or "").strip()
        if not refs:
            return ""
        if len(refs) > PromptBuilder.MAX_REFERENCES_CHARS:
            refs = refs[: PromptBuilder.MAX_REFERENCES_CHARS] + "\n...(参考文献过长，已截断)..."
        return (
            "Reference materials — the presentation content MUST be grounded in and "
            "cite these references:\n"
            + refs
            + "\n\nHow to use the references:\n"
            "1. In each slide's 'detail' and 'points', naturally incorporate and "
            "attribute the ideas, findings, data, or viewpoints from the references "
            "above (e.g. 'according to ...', '... demonstrated that ...', "
            "'X et al. found ...').\n"
            "2. Do NOT fabricate facts or numbers that contradict the references; "
            "keep the tone academic.\n"
            "3. Formal citations are handled separately — you do NOT need to output a "
            "references slide (one is appended automatically by the system)."
        )

    @staticmethod
    def _build_context_block(context: str) -> str:
        """构造参考资料/背景材料约束段落；无内容时返回空串。

        增强引导：提示 AI 区分三类材料（事实/数据、观点/结论、结构/术语），
        并明确"忠实但不逐字复制"的原则，避免整块照搬。
        """
        ctx = (context or "").strip()
        if not ctx:
            return ""
        if len(ctx) > PromptBuilder.MAX_CONTEXT_CHARS:
            # 截断时每个「=== 来源: xxx ===」章节平分额度，保证所有来源都能被 AI 看到
            original_len = len(ctx)
            ctx = PromptBuilder._truncate_context(ctx, PromptBuilder.MAX_CONTEXT_CHARS)
            ctx += f"\n...(参考材料过长，原文共 {original_len} 字符，已按来源均衡截取)..."
        return (
            "Background reference material provided by the user "
            "(helps understand the intended content of this presentation):\n"
            + ctx
            + "\n\n"
            "How to use the material above:\n"
            "1. EXTRACT, don't copy: pull out key facts, figures, viewpoints, "
            "terminology and structural suggestions, then weave them into the "
            "relevant slides' 'points' and 'detail'. Do NOT paste the material "
            "in as one block, and do NOT contradict it.\n"
            "2. Three material types and their treatment:\n"
            "   - Facts / data: keep numbers and concrete figures exactly as "
            "given; cite them naturally in 'detail'.\n"
            "   - Viewpoints / conclusions: attribute them (e.g. 'the material "
            "argues that ...') and may paraphrase but preserve the meaning.\n"
            "   - Structure / terminology: use as cues for slide ordering and "
            "wording, so the deck stays consistent with the source's framing.\n"
            "3. The material is content guidance, NOT a list of formal citations "
            "(use the 'references' field for formal citations). Skip portions that "
            "are irrelevant to the topic."
        )

    @staticmethod
    def _truncate_context(ctx: str, limit: int) -> str:
        """按 limit 截断 context：每个「=== 来源: xxx ===」章节平分额度。

        - 每个来源保留完整标注 + 各自正文的开头部分，保证所有文件都被 AI 看到，
          不会出现「只剩来源标注、正文全丢」或「后面的文件整个丢失」。
        - 章节正文优先在段落/句子边界处截断。
        - 来源标注之前的用户手写内容（前导文本）同样占一份额度。
        """
        if len(ctx) <= limit:
            return ctx
        marker_re = re.compile(r"=== 来源: .+? ===\n?")
        matches = list(marker_re.finditer(ctx))
        if not matches:
            return PromptBuilder._cut_at_boundary(ctx, limit)

        # 切成 (标注, 正文) 章节；标注之前的内容作为无标注的前导章节
        sections = []
        if matches[0].start() > 0:
            sections.append(("", ctx[: matches[0].start()].strip("\n")))
        for i, m in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(ctx)
            sections.append((m.group(0), ctx[m.end():end].strip("\n")))

        # 额度分配：标注必留；剩余额度按正文长度的「水位线」分配（短章节不浪费额度）
        overhead = sum(len(h) for h, _ in sections) + 2 * (len(sections) - 1)
        budget = max(limit - overhead, 100 * len(sections))
        remaining = sorted(range(len(sections)), key=lambda i: len(sections[i][1]))
        allowance = {}
        for n, idx in enumerate(remaining):
            share = budget // (len(remaining) - n)
            used = min(len(sections[idx][1]), share)
            allowance[idx] = used
            budget -= used

        parts = []
        for idx, (header, body) in enumerate(sections):
            if len(body) > allowance[idx]:
                body = PromptBuilder._cut_at_boundary(body, allowance[idx]) + "\n...(本段已截断)..."
            parts.append(header + body if header.endswith("\n") or not header else header + "\n" + body)
        return "\n\n".join(parts)

    @staticmethod
    def _cut_at_boundary(text: str, limit: int) -> str:
        """在 limit 之内尽量于段落/句末截断（距上限不超过 20% 时才回退到边界）。"""
        if len(text) <= limit:
            return text
        cut = text[:limit]
        floor = int(limit * 0.8)
        for seps in ("\n\n", "\n", "。", "！", "？", ". "):
            pos = cut.rfind(seps)
            if pos >= floor:
                return cut[: pos + len(seps)].rstrip()
        return cut

    def build_content_prompt(self, outline: dict) -> str:
        """构建内容扩写Prompt"""
        import json
        return self.CONTENT_PROMPT_TEMPLATE.format(
            outline=json.dumps(outline, ensure_ascii=False, indent=2),
        )

    def build_summary_prompt(self, content: str, max_length: int = 200) -> str:
        """构建摘要Prompt"""
        return self.SUMMARY_PROMPT_TEMPLATE.format(
            max_length=max_length,
            content=content,
        )
