# -*- coding: utf-8 -*-
"""核心逻辑离线单元测试（无需 API Key / 网络）

覆盖：JSON 容错解析、重试策略、Markdown 解析（编码/snake_case）、
大纲规范化（脏数据/页码重排）。运行：python tests/_test_core.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.ai_client import AIClient  # noqa: E402
from core.doc_parser import parse_reference_file, _clean_markdown  # noqa: E402
from core.outline_generator import OutlineGenerator  # noqa: E402


def _bare_client() -> AIClient:
    """绕过 __init__（避免要求 API Key）构造客户端。"""
    c = AIClient.__new__(AIClient)
    c.RETRY_BASE_DELAY = 0.0
    return c


def test_extract_json():
    c = _bare_client()
    assert c._extract_json('{"a": 1}') == {"a": 1}
    assert c._extract_json('说明\n```json\n{"a": 1,}\n```') == {"a": 1}
    assert c._extract_json('{"a": 1 "b": 2}') == {"a": 1, "b": 2}  # 缺逗号
    assert c._extract_json("{'a': 1}") == {"a": 1}  # 单引号
    assert c._extract_json('[{"title": "x"}]') == {"slides": [{"title": "x"}]}  # 顶层数组
    try:
        c._extract_json("   ")
    except ValueError:
        pass
    else:
        raise AssertionError("空内容应抛 ValueError")


class _HttpErr(Exception):
    def __init__(self, status):
        super().__init__(f"http {status}")
        self.status_code = status


def test_retry():
    c = _bare_client()
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _HttpErr(429)
        return "ok"

    assert c._with_retry(flaky) == "ok" and calls["n"] == 3

    calls["n"] = 0

    def auth_fail():
        calls["n"] += 1
        raise _HttpErr(401)

    try:
        c._with_retry(auth_fail)
    except _HttpErr:
        assert calls["n"] == 1, "401 不应重试"
    else:
        raise AssertionError("应抛出")


def test_markdown():
    out = _clean_markdown("## 标题\n使用 snake_case_name 与 *斜体* 和 **粗体**\n- 项目\n> 引用")
    assert "snake_case_name" in out, out
    assert "斜体" in out and "*" not in out
    assert "• 项目" in out and "标题" in out and "#" not in out

    with tempfile.TemporaryDirectory() as d:
        gbk = Path(d) / "gbk.md"
        gbk.write_bytes("# 中文标题\n正文内容".encode("gb18030"))
        text = parse_reference_file(str(gbk))
        assert "中文标题" in text and "正文内容" in text, text
        bom = Path(d) / "bom.md"
        bom.write_bytes("\ufeff# 带BOM\n内容".encode("utf-8"))
        assert parse_reference_file(str(bom)).startswith("带BOM")


def test_context_truncation_keeps_every_source():
    """回归：超长参考资料截断后，每个来源都必须保留正文（旧实现只剩来源标注）。"""
    from core.prompt_builder import PromptBuilder
    limit = PromptBuilder.MAX_CONTEXT_CHARS
    ctx = ("=== 来源: a.pdf ===\n" + "甲。" * 8000
           + "\n\n=== 来源: b.md ===\n" + "乙" * 9000)
    out = PromptBuilder._truncate_context(ctx, limit)
    assert "=== 来源: a.pdf ===" in out and "=== 来源: b.md ===" in out
    assert out.count("甲") > 1000 and out.count("乙") > 1000, "两个来源都应保留正文"
    assert len(out) <= limit + 200, len(out)

    block = PromptBuilder._build_context_block(ctx)
    assert "乙" in block and "已按来源均衡截取" in block

    # 未超限时原样返回；短章节不应被挤占
    short = "=== 来源: s.md ===\n短内容"
    assert PromptBuilder._truncate_context(short, limit) == short
    mixed = short + "\n\n=== 来源: big.pdf ===\n" + "丙" * 30000
    assert "短内容" in PromptBuilder._truncate_context(mixed, limit)


def test_image_fallback_chain():
    """回归：尺寸被拒(400)应换下一候选尺寸重试；401 应停用 AI 出图。"""
    import base64
    from core.image_generator import ImageGenerator

    class _Resp:
        def __init__(self, b64):
            self.data = [type("D", (), {"b64_json": b64, "url": None})()]

    class _Images:
        def __init__(self, behavior):
            self.behavior, self.sizes = behavior, []

        def generate(self, **kw):
            self.sizes.append(kw["size"])
            return self.behavior(len(self.sizes))

    def make(behavior):
        ig = ImageGenerator(client=object())
        images = _Images(behavior)
        ig.client = type("C", (), {"images": images})()
        return ig, images

    png = base64.b64encode(b"\x89PNG fake").decode()

    def reject_first(n):
        if n == 1:
            raise _HttpErr(400)
        return _Resp(png)

    ig, images = make(reject_first)
    with tempfile.TemporaryDirectory() as d:
        path = ig._generate_ai("a cat", Path(d), "s1", layout="top")
        assert path and Path(path).exists(), "第二个候选尺寸应成功"
    assert len(images.sizes) == 2 and images.sizes[0] != images.sizes[1], images.sizes

    def unauthorized(n):
        raise _HttpErr(401)

    ig, images = make(unauthorized)
    with tempfile.TemporaryDirectory() as d:
        assert ig._generate_ai("a cat", Path(d), "s1", layout="top") is None
    assert len(images.sizes) == 1 and ig.client is None, "401 不应再试其他尺寸，并应停用客户端"


def _make_minimal_pdf(path: Path, lines):
    """生成一个两页的最小 PDF（Helvetica 文本），用于验证 PyPDF2 解析链路。"""
    objs = {}
    objs[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[2] = b"<< /Type /Pages /Kids [4 0 R 6 0 R] /Count 2 >>"
    objs[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    for page_obj, content_obj, text in ((4, 5, lines[0]), (6, 7, lines[1])):
        objs[page_obj] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
                          f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj} 0 R >>").encode()
        stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
        objs[content_obj] = (f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode() + objs[num] + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for num in sorted(objs):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n").encode()
    path.write_bytes(bytes(out))


def test_pdf_parsing():
    """回归：PDF 按页提取并带 [第N页] 标注（依赖 PyPDF2，打包时也必须存在）。"""
    with tempfile.TemporaryDirectory() as d:
        pdf = Path(d) / "ref.pdf"
        _make_minimal_pdf(pdf, ["Alpha page one", "Beta page two"])
        text = parse_reference_file(str(pdf))
    assert "[第1页]" in text and "[第2页]" in text, text
    assert "Alpha" in text and "Beta" in text, text


class _FakeAI:
    def __init__(self, payload):
        self.payload = payload

    def generate_json(self, prompt, **kw):
        return self.payload


def test_outline_normalization():
    gen = OutlineGenerator.__new__(OutlineGenerator)
    from core.prompt_builder import PromptBuilder
    gen.prompt_builder = PromptBuilder()
    gen.ai_client = _FakeAI({"slides": [
        "垃圾数据",
        {"page": 9, "title": " 封面 ", "points": None, "layout": "title_slide"},
        {"page": 3, "title": "正文", "points": "要点A\n\n要点B", "detail": None,
         "image_prompt": "a cat", "image_layout": "bogus"},
        {"title": "第三", "points": [1, "  ", "x"], "image_prompt": "dog", "image_layout": "LEFT"},
    ]})
    pres = gen.generate("主题", references="文献1\n\n文献2")
    pages = [s.page for s in pres.slides]
    assert pages == [1, 2, 3, 4], pages  # 重排页码，参考文献页追加
    assert pres.slides[0].title == "封面" and pres.slides[0].points == []
    assert pres.slides[1].points == ["要点A", "要点B"] and pres.slides[1].detail == ""
    assert pres.slides[2].points == ["1", "x"] and pres.slides[2].image_layout == "left"
    assert pres.slides[1].image_layout in OutlineGenerator.VALID_IMAGE_LAYOUTS
    assert pres.slides[3].layout == "references" and pres.slides[3].points == ["文献1", "文献2"]

    gen.ai_client = _FakeAI({"slides": ["x", None]})
    try:
        gen.generate("主题")
    except ValueError:
        pass
    else:
        raise AssertionError("全是脏数据应抛 ValueError")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"✓ {t.__name__}")
    print(f"CORE_OK {len(tests)} 项核心单元测试全部通过")
