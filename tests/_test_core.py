# -*- coding: utf-8 -*-
"""核心逻辑离线单元测试（无需 API Key / 网络）

覆盖：JSON 容错解析、重试策略、Markdown 解析（编码/snake_case）、
大纲规范化（脏数据/页码重排）。运行：python tests/_test_core.py
"""
import os
import sys
import tempfile
from pathlib import Path

# 无界面运行（CI/终端）；必须在导入 PyQt 之前设置
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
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

    # 输出被 max_tokens 截断：保留已完整的页，丢弃被截断的那页（以前整体解析失败）
    def titles(text):
        return [s["title"] for s in c._extract_json(text)["slides"]]

    cut_in_string = '{"slides": [{"title":"封面","points":["a"]},{"title":"第二页","detail":"被截断的正'
    assert titles(cut_in_string) == ["封面"]
    cut_after_nested = ('```json\n{"slides": [{"title":"A","points":["a"]},'
                        '{"title":"B","points":["b","c"],"detail":"d"},{"title":"C","points":["x"]')
    assert titles(cut_after_nested) == ["A", "B"], "嵌套数组已闭合但页本身未闭合时，不应保留半页"
    assert titles('[{"title":"A"},{"title":"B"},{"title":"C","points":["x"') == ["A", "B"]
    assert titles('{"slides": [{"title":"A {x} ]"},{"title":"B","note":"cut') == ["A {x} ]"], "字符串内的括号不算"
    assert titles('{"slides": [{"title":"A"}, {"title":"B"}, ') == ["A", "B"]  # 停在逗号之后
    try:
        c._extract_json('{"slides": [{"title":"A')
    except ValueError:
        pass
    else:
        raise AssertionError("一页都没写完整时仍应报错")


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


def test_generate_json_fallback_policy():
    """JSON mode 不被支持(400)才回退普通模式；鉴权失败/已耗尽重试的超时不再白等第二轮。"""
    assert AIClient.DEFAULT_TIMEOUT >= 90, "整套大纲是长耗时非流式请求，超时不能过短"

    def make(errors):
        c = _bare_client()
        calls = []

        def fake_chat(messages, **kw):
            calls.append(kw.get("response_format"))
            err = errors[len(calls) - 1] if len(calls) <= len(errors) else None
            if err is not None:
                try:  # 与 chat() 一致：原异常包在 RuntimeError.__cause__ 中
                    raise err
                except Exception as e:
                    raise RuntimeError(f"AI调用失败: {e}") from e
            return '{"slides": []}'

        c.chat = fake_chat
        return c, calls

    c, calls = make([_HttpErr(401)])
    try:
        c.generate_json("p")
    except RuntimeError:
        pass
    else:
        raise AssertionError("401 应抛出")
    assert len(calls) == 1, f"401 不应回退再试: {calls}"

    class APITimeoutError(Exception):
        pass

    c, calls = make([APITimeoutError("timeout")])
    try:
        c.generate_json("p")
    except RuntimeError:
        pass
    assert len(calls) == 1, "已重试耗尽的超时不应再回退一轮"

    c, calls = make([_HttpErr(400)])
    assert c.generate_json("p") == {"slides": []}
    assert calls == [{"type": "json_object"}, None], "400(不支持 JSON mode) 应回退普通模式"

    c, calls = make([ValueError("AI返回内容为空")])
    assert c.generate_json("p") == {"slides": []} and len(calls) == 2, "内容问题应回退重试"


def test_log_pruning_and_noise():
    """日志只保留最新 N 个；第三方库不再把请求体写入 DEBUG 日志。"""
    import logging
    import time
    from utils.logger import prune_old_logs, quiet_noisy_loggers, setup_logger

    with tempfile.TemporaryDirectory() as d:
        base = time.time() - 1000
        for i in range(25):
            f = Path(d) / f"autoslide_{i:02d}.log"
            f.write_text("x")
            os.utime(f, (base + i, base + i))
        (Path(d) / "other.txt").write_text("keep")
        assert prune_old_logs(d, keep=20) == 5
        left = sorted(p.name for p in Path(d).glob("autoslide_*.log"))
        assert len(left) == 20 and left[0] == "autoslide_05.log" and left[-1] == "autoslide_24.log", left
        assert (Path(d) / "other.txt").exists(), "不应误删非日志文件"
        assert prune_old_logs(d, keep=20) == 0
        assert prune_old_logs(Path(d) / "不存在", keep=20) == 0

        # 回归：传入 log_dir 时 setup_logger 曾因局部 import sys 抛 UnboundLocalError
        lg = setup_logger("autoslide_test_logger", log_dir=d)
        for h in list(lg.handlers):
            h.close()
            lg.removeHandler(h)

    quiet_noisy_loggers()
    for name in ("openai", "httpx", "urllib3"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


def test_preview_escaping_and_thumbnails():
    """预览：AI 文本中的 < > & 必须转义；缩略图是纯文本而非 HTML 源码；空演示文稿不崩溃。"""
    app = _qapp()
    from ui.preview_widget import PreviewWidget
    from settings_module import Presentation, Slide

    p = Presentation(title="t")
    p.add_slide(Slide(page=0, title="R&D <b>加粗</b>\n换行", points=["a<b 且 c>d", "x & y"],
                      detail="第一行\n第二行 <script>x</script>", notes="备注 & 说明"))
    p.add_slide(Slide(page=0, title="参考", layout="references", points=["文献"]))
    w = PreviewWidget()
    w.show()
    w.update_preview(p)
    app.processEvents()

    plain = w.main_preview.toPlainText()
    for expect in ("R&D <b>加粗</b>", "a<b 且 c>d", "x & y", "<script>x</script>", "备注 & 说明"):
        assert expect in plain, f"{expect!r} 应按字面显示: {plain!r}"
    html = w.main_preview.toHtml()
    assert "<script" not in html.lower().replace("&lt;script", "")

    t0, t1 = w.thumbnail_list.item(0), w.thumbnail_list.item(1)
    assert "<div" not in t0.text() and t0.text().startswith("第1页  R&D <b>加粗</b> 换行"), t0.text()
    assert t0.text().endswith("\n右侧") and t1.text().endswith("\n参考"), (t0.text(), t1.text())
    assert "&lt;" in t0.toolTip() and "a&lt;b" in t0.toolTip()

    w.update_preview(Presentation(title="空"))  # 以前会 IndexError
    assert w.thumbnail_list.count() == 0
    w.deleteLater()


def test_main_window_small_screen_status_and_theme():
    """主窗口：1080p@150% 的 690px 可用高度下不再被写死的最小尺寸撑出屏幕；
    状态栏随 Key 配置变化；切换主题后预览按新配色重绘且保持当前页。"""
    import settings_module.settings as sm
    from PyQt6.QtCore import Qt

    app = _qapp()
    with tempfile.TemporaryDirectory() as d:
        orig_dir = sm.Settings._get_config_dir
        sm.Settings._get_config_dir = lambda self: Path(d)
        sm.reset_settings()
        try:
            from ui.main_window import MainWindow
            from settings_module import Presentation, Slide
            w = MainWindow()
            w.setWindowState(Qt.WindowState.WindowNoState)
            w.resize(1280, 690)
            w.show()
            app.processEvents()

            assert w.minimumSizeHint().height() < 400, "最小高度应由布局决定，不能写死 800"
            assert w.height() == 690, w.height()
            sc = w.generator_scroll
            assert sc.x() + sc.width() <= w.preview.x(), "左侧表单与预览不应重叠"
            # 表单高于视口时可以滚动到「生成」按钮
            bar = sc.verticalScrollBar()
            assert bar.maximum() > 0, "690px 高度下表单应出现滚动条"
            bar.setValue(bar.maximum())
            app.processEvents()
            assert not w.generator.generate_btn.visibleRegion().isEmpty(), "滚动后必须能点到生成按钮"

            assert "请先在「设置」中配置 API Key" in w.statusBar().currentMessage()
            sm.get_settings().save_ai_config({"api_key": "k"})
            w.refresh_status()
            assert w.statusBar().currentMessage() == "就绪"

            p = Presentation(title="t")
            p.add_slide(Slide(page=0, title="A", points=["x"]))
            p.add_slide(Slide(page=0, title="B", points=["y"]))
            w.preview.update_preview(p)
            w.preview.thumbnail_list.setCurrentRow(1)
            app.processEvents()
            before = w.preview.main_preview.toHtml()
            w.toggle_theme()
            app.processEvents()
            assert w.preview.thumbnail_list.currentRow() == 1, "切换主题不应跳回第一页"
            assert w.preview.main_preview.toHtml() != before, "预览应按新主题重绘"
            w.toggle_theme()  # 复原，避免影响后续测试
            w.deleteLater()
        finally:
            sm.Settings._get_config_dir = orig_dir
            sm.reset_settings()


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

    # 429 限流：先对同一尺寸退避重试，成功即返回，而不是立刻换尺寸继续撞限流
    ImageGenerator.TRANSIENT_BASE_DELAY = 0.0

    def rate_limited_twice(n):
        if n <= 2:
            raise _HttpErr(429)
        return _Resp(png)

    ig, images = make(rate_limited_twice)
    with tempfile.TemporaryDirectory() as d:
        path = ig._generate_ai("a cat", Path(d), "s1", layout="top")
        assert path and Path(path).exists()
    assert images.sizes == [images.sizes[0]] * 3, f"限流应原尺寸重试: {images.sizes}"

    # 持续 429：退避重试用尽后直接放弃（换尺寸无意义），返回 None 交给 Pillow 兜底
    def always_429(n):
        raise _HttpErr(429)

    ig, images = make(always_429)
    with tempfile.TemporaryDirectory() as d:
        assert ig._generate_ai("a cat", Path(d), "s1", layout="top") is None
    assert images.sizes == [images.sizes[0]] * (ImageGenerator.TRANSIENT_RETRIES + 1), images.sizes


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


def test_docx_txt_and_encrypted_pdf():
    """Word(.docx)/TXT 解析（仅标准库）；加密 PDF 给出准确提示而不是误报"扫描件"。"""
    import zipfile

    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = (
        f'<w:document xmlns:w="{W}"><w:body>'
        '<w:p><w:r><w:t>人工智能概述</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        '<w:r><w:t>要点 A</w:t></w:r><w:r><w:tab/></w:r><w:r><w:t>续</w:t></w:r></w:p>'
        '<w:p></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>单元格1</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>R&amp;D &lt;x&gt;</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        '</w:body></w:document>'
    )
    with tempfile.TemporaryDirectory() as d:
        docx = Path(d) / "ref.docx"
        with zipfile.ZipFile(docx, "w") as zf:
            zf.writestr("word/document.xml", body)
        text = parse_reference_file(str(docx))
        assert text.splitlines() == ["人工智能概述", "• 要点 A\t续", "单元格1", "R&D <x>"], text.splitlines()

        bad = Path(d) / "bad.docx"
        bad.write_bytes(b"not a zip")
        for p, expect in ((bad, "无法打开"),):
            try:
                parse_reference_file(str(p))
            except ValueError as e:
                assert expect in str(e), str(e)
            else:
                raise AssertionError("损坏的 docx 应抛 ValueError")
        empty = Path(d) / "empty.docx"
        with zipfile.ZipFile(empty, "w") as zf:
            zf.writestr("word/document.xml", f'<w:document xmlns:w="{W}"><w:body/></w:document>')
        try:
            parse_reference_file(str(empty))
        except ValueError as e:
            assert "无有效文本" in str(e)
        else:
            raise AssertionError("空文档应抛 ValueError")

        gbk = Path(d) / "note.txt"
        gbk.write_bytes("中文笔记：第一点\n第二点".encode("gb18030"))
        assert parse_reference_file(str(gbk)).startswith("中文笔记")

        legacy = Path(d) / "x.doc"
        legacy.write_bytes(b"\xd0\xcf\x11\xe0")
        try:
            parse_reference_file(str(legacy))
        except ValueError as e:
            assert "不支持" in str(e) and ".docx" in str(e)
        else:
            raise AssertionError("旧版 .doc 应提示不支持")

        # 加密 PDF（空密码打不开）：应提示"已加密"，而不是"可能是扫描件"
        try:
            from PyPDF2 import PdfReader, PdfWriter
            w = PdfWriter()
            w.add_blank_page(200, 200)
            w.encrypt("secret")
            enc = Path(d) / "enc.pdf"
            with open(enc, "wb") as f:
                w.write(f)
            assert PdfReader(str(enc)).is_encrypted
        except Exception as e:  # 缺 cryptography 等：无法构造样本则跳过这一项
            print(f"  (跳过加密 PDF 样本: {e})")
        else:
            try:
                parse_reference_file(str(enc))
            except ValueError as e:
                assert "加密" in str(e) and "扫描" not in str(e), str(e)
            else:
                raise AssertionError("加密 PDF 应抛 ValueError")


def _qapp():
    """进程内唯一的 QApplication（QWidget 与 QThread 测试共用）。"""
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _make_pipeline_fixture():
    """构造 GenerateThread + 假出图器（记录并发峰值与调用数）。"""
    import threading
    import time
    _qapp()
    import ui.generator_widget as gw
    from settings_module import Presentation, Slide

    class FakeGen:
        def __init__(self):
            self.active = self.peak = self.calls = 0
            self.lock = threading.Lock()

        def generate(self, prompt, **kw):
            with self.lock:
                self.active += 1
                self.calls += 1
                self.peak = max(self.peak, self.active)
            time.sleep(0.2)
            with self.lock:
                self.active -= 1
            return f"/fake/{kw['filename_prefix']}.png"

    class FakeSettings:
        def get_ppt_config(self):
            return {"enable_images": True}

    fake = FakeGen()
    gw.ImageGenerator = lambda: fake
    gw.get_settings = lambda: FakeSettings()
    pres = Presentation(title="t")
    for i in range(6):
        pres.add_slide(Slide(page=0, title=f"页{i}", image_prompt="a cat"))
    thread = gw.GenerateThread("t", 5, "zh", "Business")
    return gw, thread, pres, fake


def test_parallel_image_generation():
    """回归：插图并发生成（峰值=IMAGE_WORKERS），总耗时远小于串行，进度单调不回退。"""
    import time
    gw, thread, pres, fake = _make_pipeline_fixture()
    percents = []
    thread.progress_step.connect(lambda p, m, e: percents.append(p))
    t0 = time.monotonic()
    thread._generate_images(pres)
    elapsed = time.monotonic() - t0
    assert fake.peak == gw.GenerateThread.IMAGE_WORKERS, fake.peak
    assert elapsed < 6 * 0.2 * 0.75, f"并发应明显快于串行(1.2s)，实际 {elapsed:.2f}s"
    assert all(s.image_path for s in pres.slides)
    assert percents == sorted(percents) and percents[-1] == gw.STAGE_IMAGES_END, percents


def test_cancel_image_generation():
    """回归：取消后不再派发新的出图任务，且不抛异常。"""
    gw, thread, pres, fake = _make_pipeline_fixture()
    thread.cancel()
    thread._generate_images(pres)
    assert fake.calls == 0 and not any(s.image_path for s in pres.slides)

    gw, thread, pres, fake = _make_pipeline_fixture()
    seen = []

    def on_progress(p, m, e):
        seen.append(p)
        if len(seen) == 2:  # 首张完成后立刻取消
            thread.cancel()

    thread.progress_step.connect(on_progress)
    thread._generate_images(pres)
    assert 0 < fake.calls < 6, fake.calls
    assert thread.is_cancelled()


def test_generator_widget_flow():
    """集成：用假的大纲生成器驱动真实 GeneratorWidget，验证成功 / 取消两条界面路径。"""
    import time
    app = _qapp()
    import ui.generator_widget as gw
    from settings_module import Presentation, Slide

    class FakeSettings:
        def get_ai_config(self):
            return {"api_key": "k"}

        def get_ppt_config(self):
            return {"enable_images": False}

    delay = {"s": 0.0}

    class FakeOutline:
        def generate(self, topic, pages, lang, style, references="", context="", should_stop=None):
            time.sleep(delay["s"])
            pres = Presentation(title=topic)
            pres.add_slide(Slide(page=0, title="封面"))
            return pres

    gw.get_settings = lambda: FakeSettings()
    gw.OutlineGenerator = FakeOutline

    def spin(cond, timeout=8.0):
        t0 = time.monotonic()
        while not cond() and time.monotonic() - t0 < timeout:
            app.processEvents()
            time.sleep(0.01)
        assert cond(), "等待界面状态超时"

    widget = gw.GeneratorWidget()
    widget.topic_input.setText("测试主题")
    assert widget.cancel_btn.isHidden(), "空闲时不应显示取消按钮"

    # 路径 1：正常完成
    widget.start_generate()
    assert not widget.cancel_btn.isHidden() and not widget.generate_btn.isEnabled()
    spin(lambda: widget.thread is None)
    assert widget.current_presentation is not None
    assert widget.cancel_btn.isHidden() and widget.generate_btn.isEnabled()
    assert widget.progress_label.objectName() == "doneLabel"

    # 路径 2：生成中取消
    widget.current_presentation = None
    delay["s"] = 0.4
    widget.start_generate()
    assert widget.progress_label.objectName() == "progressLabel", "新一轮生成应还原进度样式"
    widget.cancel_generate()
    assert not widget.cancel_btn.isEnabled(), "取消中不应重复点击"
    spin(lambda: widget.thread is None)
    assert widget.progress_label.text() == "已取消生成"
    assert widget.current_presentation is None, "取消后不应产出结果"
    assert widget.cancel_btn.isHidden() and widget.generate_btn.isEnabled()

    # 导出：默认文件名取自标题并去掉非法字符；手输无扩展名时自动补 .pptx；记住上次目录
    widget.current_presentation = Presentation(title='a/b:c?*')
    assert Path(widget._default_export_path()).name == "a_b_c.pptx", widget._default_export_path()
    built = []

    class FakeBuilder:
        def build(self, pres, path):
            built.append(path)
            Path(path).write_bytes(b"x")

    with tempfile.TemporaryDirectory() as d:
        orig = (gw.PPTXBuilder, gw.QFileDialog.getSaveFileName, gw.QMessageBox.information)
        gw.PPTXBuilder = FakeBuilder
        gw.QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (str(Path(d) / "out"), ""))
        gw.QMessageBox.information = staticmethod(lambda *a, **k: None)
        try:
            widget.export_pptx()
            assert built == [str(Path(d) / "out.pptx")] and (Path(d) / "out.pptx").exists(), built
            assert Path(widget._default_export_path()).parent == Path(d)
        finally:
            gw.PPTXBuilder, gw.QFileDialog.getSaveFileName, gw.QMessageBox.information = orig
    widget.deleteLater()


def test_image_key_not_leaked_to_other_hosts():
    """安全回归：文本模型 Key 只能发给同一主机；不能因图像接口默认是 Agnes 就把 OpenAI/DeepSeek Key 发过去。"""
    from core.image_generator import ImageGenerator as IG

    agnes = "https://apihub.agnes-ai.com/v1"
    r = IG.resolve_image_api_key

    old_env = os.environ.pop("AGNES_API_KEY", None)
    try:
        # 专用 Key 优先
        assert r({"api_key": "ai"}, {"image_api_key": " img "}, agnes) == ("img", "image_api_key")
        # 不同主机：不复用（旧实现会把 OpenAI Key 发给 Agnes）
        assert r({"api_key": "sk-openai", "base_url": "https://api.openai.com/v1"}, {}, agnes) == ("", "")
        assert r({"api_key": "sk-ds", "base_url": "https://api.deepseek.com/v1"}, {}, agnes) == ("", "")
        assert r({"api_key": "sk-openai"}, {}, agnes) == ("", ""), "未填 base_url 默认视为 api.openai.com"
        # 同一主机（大小写/路径不同）：复用
        key, src = r({"api_key": "k", "base_url": "https://API.OpenAI.com/v1/"}, {}, "https://api.openai.com/v1")
        assert key == "k" and "同一服务" in src
        assert r({"api_key": "k", "base_url": agnes}, {}, agnes)[0] == "k"
        # 仅主机名后缀相似的钓鱼域名不算同一服务
        assert r({"api_key": "k", "base_url": "https://api.openai.com.evil.io/v1"}, {},
                 "https://api.openai.com/v1") == ("", "")
        # 非法 URL 不崩溃
        assert r({"api_key": "k", "base_url": "not a url"}, {}, "://") == ("", "")

        # 环境变量 AGNES_API_KEY 只发给 Agnes
        os.environ["AGNES_API_KEY"] = "env-key"
        assert r({}, {}, agnes) == ("env-key", "env AGNES_API_KEY")
        assert r({}, {}, "https://api.openai.com/v1") == ("", "")
        assert r({}, {}, "https://evil-agnes-ai.com/v1") == ("", "")
    finally:
        os.environ.pop("AGNES_API_KEY", None)
        if old_env is not None:
            os.environ["AGNES_API_KEY"] = old_env

    # 端到端：只配了 OpenAI Key + 默认 Agnes 图像接口 → 不建立 AI 图像客户端（走本地兜底）
    class FakeSettings:
        def get_ai_config(self):
            return {"api_key": "sk-openai", "base_url": "https://api.openai.com/v1"}

        def get_ppt_config(self):
            return {"image_base_url": agnes, "image_api_key": ""}

    ig = IG.__new__(IG)
    ig.settings, ig.client = FakeSettings(), None
    saved_env = os.environ.pop("AGNES_API_KEY", None)  # 本机可能设置了该变量，屏蔽后才能测"仅文本模型 Key"的场景
    try:
        ig._connect()
    finally:
        if saved_env is not None:
            os.environ["AGNES_API_KEY"] = saved_env
    assert ig.client is None, "不同服务的文本模型 Key 不能用于图像接口"


def test_image_session_dir_reused():
    """回归：同一次生成内多张图共用一个会话目录（旧实现每张图一个目录）。"""
    from core.image_generator import ImageGenerator
    with tempfile.TemporaryDirectory() as d:
        old_root = ImageGenerator._IMAGES_ROOT
        ImageGenerator._IMAGES_ROOT = Path(d)
        try:
            a, b = ImageGenerator(client=object()), ImageGenerator(client=object())
            first = a._instance_session_dir()
            assert a._instance_session_dir() == first
            assert b._instance_session_dir() != first
            assert len([p for p in Path(d).iterdir() if p.is_dir()]) == 2
        finally:
            ImageGenerator._IMAGES_ROOT = old_root


def test_secret_storage():
    """回归：API Key 加密落盘、旧明文自动迁移、导出不含密钥、导入保留本机密钥。"""
    import json
    import settings_module.settings as sm
    from settings_module import secure

    with tempfile.TemporaryDirectory() as d:
        cfg = Path(d) / "settings.json"
        orig = sm.Settings._get_config_dir
        sm.Settings._get_config_dir = lambda self: Path(d)
        try:
            s = sm.Settings()
            s.save_ai_config({"api_key": "sk-test-12345"})
            s.save_ppt_config({"image_api_key": "img-key-999"})
            raw = cfg.read_text(encoding="utf-8")
            if secure.is_available():
                assert "sk-test-12345" not in raw and "img-key-999" not in raw, "密钥不应明文落盘"
                assert json.loads(raw)["ai"]["api_key"].startswith(secure.PREFIX)

            s2 = sm.Settings()  # 重新加载应解密回明文
            assert s2.get_ai_config()["api_key"] == "sk-test-12345"
            assert s2.get_ppt_config()["image_api_key"] == "img-key-999"

            # 旧版明文配置：能读取，并在加载后自动改写为加密格式
            data = json.loads(raw)
            data["ai"]["api_key"] = "legacy-plain"
            data["ppt"]["image_api_key"] = ""
            cfg.write_text(json.dumps(data), encoding="utf-8")
            s3 = sm.Settings()
            assert s3.get_ai_config()["api_key"] == "legacy-plain"
            if secure.is_available():
                assert "legacy-plain" not in cfg.read_text(encoding="utf-8"), "明文应被迁移加密"

            # 导出不含密钥；导入不含密钥的文件时保留本机已有密钥
            out = Path(d) / "export.json"
            assert s3.export_config(str(out))
            assert json.loads(out.read_text(encoding="utf-8"))["ai"]["api_key"] == ""
            assert s3.import_config(str(out))
            assert s3.get_ai_config()["api_key"] == "legacy-plain"

            # 损坏/来自其他用户的密文：返回空串而不是崩溃
            assert secure.unprotect(secure.PREFIX + "@@@") == ""
        finally:
            sm.Settings._get_config_dir = orig


def test_settings_dialog_provider_and_connection():
    """设置页：供应商可保存/回填；测试连接用界面未保存的值、后台线程、错误可读。"""
    import json
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import settings_module.settings as sm

    state = {"auth": None, "status": 200}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state["auth"] = self.headers.get("Authorization")
            if state["status"] != 200:
                body = json.dumps({"error": {"message": "bad key", "type": "auth"}}).encode()
            else:
                body = json.dumps({
                    "id": "x", "object": "chat.completion", "created": 0, "model": "m",
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": "pong"}}],
                }).encode()
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}/v1"

    app = _qapp()
    from PyQt6.QtWidgets import QMessageBox
    import ui.settings_dialog as sd

    shown = []
    orig_info, orig_crit, orig_warn = QMessageBox.information, QMessageBox.critical, QMessageBox.warning
    QMessageBox.warning = staticmethod(lambda *a, **k: shown.append(("warn", a[2])))
    QMessageBox.information = staticmethod(lambda *a, **k: shown.append(("ok", a[2])))
    QMessageBox.critical = staticmethod(lambda *a, **k: shown.append(("err", a[2])))

    def wait_done(dlg, timeout=10):
        end = time.time() + timeout
        while time.time() < end and (dlg._test_thread is not None or sd._RUNNING_TESTS):
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()

    with tempfile.TemporaryDirectory() as d:
        orig_dir = sm.Settings._get_config_dir
        sm.Settings._get_config_dir = lambda self: Path(d)
        sm.reset_settings()
        try:
            dlg = sd.SettingsDialog()
            dlg.show()
            # 预设填充：切到 DeepSeek 自动带出模型与地址
            dlg.provider_combo.setCurrentIndex(1)
            assert dlg.base_url_input.text() == "https://api.deepseek.com/v1"
            assert dlg.model_input.text() == "deepseek-chat"
            # 自定义不覆盖已有内容
            dlg.provider_combo.setCurrentIndex(3)
            assert dlg.base_url_input.text() == "https://api.deepseek.com/v1"

            # 无 Key：不发请求
            dlg.api_key_input.setText("")
            dlg.test_connection()
            assert shown and shown[-1][0] == "warn" and state["auth"] is None and dlg._test_thread is None
            shown.clear()

            # 界面值（未保存）用于测试，且按钮在测试中禁用、结束后恢复
            dlg.base_url_input.setText(base)
            dlg.model_input.setText("m")
            dlg.api_key_input.setText("  sk-ui-only  ")
            assert "sk-ui-only" not in json.dumps(sm.get_settings().get_ai_config())
            dlg.test_connection()
            assert not dlg.test_btn.isEnabled()
            wait_done(dlg)
            assert dlg.test_btn.isEnabled() and dlg.test_btn.text() == "测试连接"
            assert shown == [("ok", "API连接正常！\n\n响应摘要:\npong")], shown
            assert state["auth"] == "Bearer sk-ui-only", state["auth"]
            shown.clear()

            # 401：不重试、给出可读错误
            state["status"] = 401
            t0 = time.time()
            dlg.test_connection()
            wait_done(dlg)
            assert shown and shown[0][0] == "err" and "bad key" in shown[0][1], shown
            assert time.time() - t0 < 5, "测试连接不应重试等待"

            # 保存后重新打开：供应商回填
            dlg.save_btn.click()
            dlg2 = sd.SettingsDialog()
            assert dlg2.provider_combo.currentIndex() == 3
            assert sm.get_settings().get_ai_config()["provider"] == "custom"
            assert sm.get_settings().get_ai_config()["api_key"] == "sk-ui-only"
        finally:
            sm.Settings._get_config_dir = orig_dir
            sm.reset_settings()
            QMessageBox.information, QMessageBox.critical, QMessageBox.warning = orig_info, orig_crit, orig_warn
            srv.shutdown()


class _FakeAI:
    def __init__(self, payload):
        self.payload = payload

    def generate_json(self, prompt, **kw):
        return self.payload


class _ScriptedAI:
    """按调用顺序返回预设响应，并记录收到的 prompt。"""
    def __init__(self, *responses):
        self.responses, self.prompts = list(responses), []

    def generate_json(self, prompt, **kw):
        self.prompts.append(prompt)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _slides(start, end):
    return {"slides": [{"title": f"页{i}", "points": [f"要点{i}"], "detail": "d",
                        "image_prompt": "p"} for i in range(start, end + 1)]}


def test_outline_continuation():
    """页数多时首轮被截断：按批续写补齐，续写 prompt 带已有标题且只在最后一批要求结尾页。"""
    from core.prompt_builder import PromptBuilder

    def make(ai):
        gen = OutlineGenerator.__new__(OutlineGenerator)
        gen.prompt_builder = PromptBuilder()
        gen.ai_client = ai
        return gen

    # 首轮只回 4 页，目标 25 页 → 续写 10 页(5-14) + 最后一批 11 页(15-25，避免留下 1 页零头、缺结尾页)
    ai = _ScriptedAI(_slides(1, 4), _slides(5, 14), _slides(15, 25))
    pres = make(ai).generate("主题{含花括号}", page_count=25, context="材料{x}")
    assert [s.title for s in pres.slides] == [f"页{i}" for i in range(1, 26)], len(pres.slides)
    assert [s.page for s in pres.slides] == list(range(1, 26))
    assert len(ai.prompts) == 3
    p2, p3 = ai.prompts[1], ai.prompts[2]
    assert "页1\n" in p2 and "页4" in p2 and "slides 5 to 14" in p2 and "do NOT write the Summary" in p2
    assert "主题{含花括号}" in p2 and "材料{x}" in p2, "用户原文里的花括号不能破坏 prompt"
    assert "slides 15 to 25" in p3 and "finish with a Summary slide" in p3 and "页14" in p3

    # 重复标题被过滤；续写全是重复则停止，不死循环
    ai = _ScriptedAI(_slides(1, 5), _slides(1, 5))
    pres = make(ai).generate("主题", page_count=12)
    assert len(pres.slides) == 5 and len(ai.prompts) == 2

    # 续写失败：保留已有页面而不是整体失败
    ai = _ScriptedAI(_slides(1, 6), RuntimeError("AI调用失败: boom"))
    pres = make(ai).generate("主题", page_count=12)
    assert len(pres.slides) == 6

    # 页数达标 / 仅差 1 页：不续写
    ai = _ScriptedAI(_slides(1, 9))
    assert len(make(ai).generate("主题", page_count=10).slides) == 9 and len(ai.prompts) == 1

    # 用户取消：续写轮次之间检查取消标记，不再发起后续的阻塞请求
    ai = _ScriptedAI(_slides(1, 4), _slides(5, 14), _slides(15, 25))
    flag = {"stop": False}

    def stop_after_first():
        return flag["stop"]

    gen = make(ai)
    orig = ai.generate_json

    def gen_json(prompt, **kw):
        out = orig(prompt, **kw)
        if len(ai.prompts) == 2:  # 首轮大纲(1) + 第一轮续写(2) 返回后，用户点了取消
            flag["stop"] = True
        return out

    ai.generate_json = gen_json
    pres = gen.generate("主题", page_count=25, should_stop=stop_after_first)
    assert len(ai.prompts) == 2 and len(pres.slides) == 14, (len(ai.prompts), len(pres.slides))

    # 参考文献页追加在补齐之后
    ai = _ScriptedAI(_slides(1, 3), _slides(4, 6))
    pres = make(ai).generate("主题", page_count=6, references="文献A")
    assert [s.layout for s in pres.slides][-1] == "references" and len(pres.slides) == 7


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
