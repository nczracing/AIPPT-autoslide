# -*- coding: utf-8 -*-
"""
参考文档解析器
将用户上传的 PDF / Markdown 文件解析为纯文本，供 Prompt 上下文注入。

设计要点：
- PDF 用 PyPDF2 逐页提取，保留页边界与总页数，便于 AI 理解结构
- Markdown 清理标记语法（标题#/链接/图片/代码块），保留可读层级
- 统一入口 parse_reference_file 返回 (纯文本, 文件名)，失败抛 ValueError
- 输出截断保护：单文件超过 MAX_FILE_CHARS 时截断并标注
"""
import logging
import re
from pathlib import Path

logger = logging.getLogger("autoslide")

# 单文件最大注入字符数（与 prompt_builder.MAX_CONTEXT_CHARS 配合，
# 这里取更宽松的上限，最终由 prompt_builder 二次截断）
MAX_FILE_CHARS = 12000


def parse_reference_file(file_path: str) -> str:
    """解析参考文件为纯文本。

    根据扩展名路由到 PDF / Markdown 解析器。
    返回清洗后的文本；文件不存在或解析失败时抛出 ValueError。
    """
    path = Path(file_path)
    if not path.exists():
        raise ValueError(f"文件不存在: {file_path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        text = _parse_pdf(path)
    elif suffix in (".md", ".markdown"):
        text = _parse_markdown(path)
    elif suffix == ".txt":
        text = _read_text_auto(path)
    elif suffix == ".docx":
        text = _parse_docx(path)
    else:
        raise ValueError(f"不支持的文件类型: {suffix}（支持 .pdf / .docx / .md / .txt）")

    text = text.strip()
    if not text:
        raise ValueError(f"文件无有效文本内容: {path.name}")

    if len(text) > MAX_FILE_CHARS:
        text = text[:MAX_FILE_CHARS] + f"\n...(内容过长，已截取前 {MAX_FILE_CHARS} 字符)..."

    return text


def _parse_pdf(path: Path) -> str:
    """用 PyPDF2 逐页提取 PDF 文本，带页边界标注。"""
    try:
        from PyPDF2 import PdfReader
    except ImportError:
        raise ValueError("PDF 解析需要 PyPDF2，请确认依赖已安装") from None

    try:
        reader = PdfReader(str(path))
    except Exception as e:
        raise ValueError(f"PDF 打开失败（可能已损坏）: {e}") from e

    # 加密文件检查
    if reader.is_encrypted:
        try:
            # 空密码解密失败时 PyPDF2 返回 0（NOT_DECRYPTED）而不是抛异常
            decrypted = int(reader.decrypt(""))
        except Exception:
            decrypted = 0
        if decrypted == 0:
            raise ValueError("PDF 已加密（需要密码），无法读取；请先解除加密再上传") from None

    pages = []
    total_chars = 0
    for i, page in enumerate(reader.pages, 1):
        # 已超过注入上限则不再提取后续页（大 PDF 提取很慢，且结果会被截断）
        if total_chars > MAX_FILE_CHARS:
            logger.info("PDF 文本已超上限，跳过第 %d 页起的提取: %s", i, path.name)
            break
        try:
            page_text = page.extract_text() or ""
        except Exception:
            page_text = ""
        page_text = page_text.strip()
        if page_text:
            # 页数标注帮助 AI 理解原文结构
            pages.append(f"[第{i}页]\n{page_text}")
            total_chars += len(page_text)

    if not pages:
        raise ValueError(
            "PDF 无可提取文本（可能是扫描件）。"
            "建议先用 OCR 工具预处理（如 OCRmyPDF、Adobe Acrobat 的 OCR 功能）"
            "再上传，或直接提供 .md / 可复制文本的 PDF。"
        )

    return "\n\n".join(pages)


_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MAX_DOCX_XML_BYTES = 30 * 1024 * 1024  # 防止异常/恶意压缩包解压后撑爆内存


def _parse_docx(path: Path) -> str:
    """提取 .docx 正文文本（仅标准库：docx 本质是 zip + XML），保留段落、表格单元格与列表层级。"""
    import zipfile
    import xml.etree.ElementTree as ET

    try:
        with zipfile.ZipFile(path) as zf:
            try:
                info = zf.getinfo("word/document.xml")
            except KeyError:
                raise ValueError("不是有效的 Word 文档（缺少正文）") from None
            if info.file_size > _MAX_DOCX_XML_BYTES:
                raise ValueError("Word 文档正文过大，请拆分后再上传")
            xml_bytes = zf.read(info)
        root = ET.fromstring(xml_bytes)
    except zipfile.BadZipFile:
        raise ValueError("Word 文档无法打开（文件损坏，或是旧版 .doc 另存为 .docx 后再试）") from None
    except ET.ParseError as e:
        raise ValueError(f"Word 文档内容解析失败: {e}") from e

    def para_text(p) -> str:
        parts = []
        for node in p.iter():
            tag = node.tag
            if tag == _W_NS + "t":
                parts.append(node.text or "")
            elif tag == _W_NS + "tab":
                parts.append("\t")
            elif tag in (_W_NS + "br", _W_NS + "cr"):
                parts.append("\n")
        return "".join(parts).strip()

    lines = []
    for p in root.iter(_W_NS + "p"):
        text = para_text(p)
        if not text:
            continue
        # 列表段落（带 numPr）加项目符号，帮助 AI 识别要点结构
        ppr = p.find(_W_NS + "pPr")
        if ppr is not None and ppr.find(_W_NS + "numPr") is not None:
            text = "• " + text
        lines.append(text)
    return "\n".join(lines)


def _parse_markdown(path: Path) -> str:
    """读取 Markdown 并清理标记语法，保留可读结构与层级。"""
    raw = _read_text_auto(path)
    text = _clean_markdown(raw)
    if not text.strip():
        raise ValueError("Markdown 无有效内容")
    return text


def _read_text_auto(path: Path) -> str:
    """按 UTF-8(BOM) → GB18030 顺序尝试解码，避免中文 Windows 下 GBK 文件被丢字。"""
    data = path.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _clean_markdown(text: str) -> str:
    """清理 Markdown 标记语法，转为可读纯文本。

    处理：
    - 标题 # → 保留文字（去 #）
    - 加粗/斜体 **__* → 去标记留文字
    - 链接 [text](url) → 保留 text
    - 图片 ![alt](url) → 删除
    - 代码块 ``` → 保留内容（去围栏）
    - 无序/有序列表标记 → 保留为 • / 数字
    - HTML 标签 → 删除
    """
    lines = text.splitlines()
    cleaned = []
    in_code_block = False
    for line in lines:
        # 代码块围栏：跳过 fence 行（```lang / ```），保留代码内容（F-06）
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
            continue

        if in_code_block:
            cleaned.append(line)
            continue

        out = line
        # 图片行（先清除行内图片语法，避免后续链接规则把 ![alt](url) 误匹配成 "!alt"）
        out = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", out)
        # 标题：# / ## / ### → 去 # 留文字
        out = re.sub(r"^#{1,6}\s*", "", out)
        # 加粗/斜体标记去除
        out = re.sub(r"(\*\*|__)(.*?)\1", r"\2", out)
        # 斜体：下划线仅在词边界处生效，避免 snake_case 标识符被吞掉下划线
        out = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", out)
        out = re.sub(r"(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])", r"\1", out)
        # 链接 [text](url) → text
        out = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", out)
        # 行内代码 `code` → code
        out = re.sub(r"`([^`]+)`", r"\1", out)
        # 块引用 > → 去标记留文字
        out = re.sub(r"^\s*>\s?", "", out)
        # 无序列表 - / * / + → •
        out = re.sub(r"^\s*[-*+]\s+", "• ", out)
        # 水平线 --- / *** → 删除
        if re.match(r"^\s*([-*_]){3,}\s*$", out):
            continue
        # HTML 标签删除
        out = re.sub(r"<[^>]+>", "", out)
        # 图片清除后若整行只剩空白则跳过
        if not out.strip():
            continue
        cleaned.append(out)

    # 合并多余空行
    result_lines = []
    prev_blank = False
    for ln in cleaned:
        if ln.strip() == "":
            if not prev_blank:
                result_lines.append("")
            prev_blank = True
        else:
            result_lines.append(ln)
            prev_blank = False

    return "\n".join(result_lines).strip()
