"""Regression checks for article conversion, references and editorial markers."""
from pathlib import Path
import tempfile
import unittest

from bs4 import BeautifulSoup
from render_wechat import render
from check_wechat import check


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'draft.md'
        self.output = self.root / 'out' / 'draft.html'
        self.output.parent.mkdir()

    def convert(self, source):
        self.source.write_text(source, encoding='utf-8')
        document, report = render(self.source, self.output)
        self.output.write_text(document, encoding='utf-8')
        return BeautifulSoup(document, 'html.parser'), report

    def test_no_references_code_and_list(self):
        soup, report = self.convert('# 新标题\n\n- **操作。**说明\n\n```python\n>>> print("[99]")\n```\n\n> 引用内容\n')
        self.assertEqual(soup.title.string, '新标题')
        self.assertIn('>>> print("[99]")', soup.pre.get_text())
        self.assertFalse(soup.find('sup'))
        self.assertIn('操作。说明', soup.get_text())
        self.assertEqual(report['references'], 0)
        check(self.source, self.output)

    def test_references_and_literal_numbers(self):
        soup, report = self.convert('# 测试\n\n正文[1][2]，代码 `[88]`，链接 [99](https://example.org)。\n\n参考资料\n\n1. [甲](https://example.org/a_(b))\n2. [乙](http://example.org/?a=1&b=2)\n')
        self.assertEqual(soup.sup.get_text(), '[1][2]')
        self.assertEqual(len(soup.select('sup')), 1)
        self.assertIn('https://example.org/a_(b)', soup.get_text())
        self.assertEqual(report['references'], 2)
        self.assertEqual(len(soup.find_all('a')), 1)
        check(self.source, self.output)

    def test_copy_scope_and_caption(self):
        source = '# 大标题\n\n前言\n\n![示例](https://example.org/p.png)\n\n图注含[出处](https://example.org)。\n\n## 分节\n\n后文'
        soup, _ = self.convert(source)
        body = soup.select_one('#article-body')
        self.assertEqual(len(soup.find_all('button')), 1)
        self.assertEqual(soup.h1.find_next_sibling()['id'], 'copy-tools')
        self.assertIsNone(body.find(['h1', 'button', 'script', 'style']))
        self.assertTrue(body.get_text(strip=True).startswith('前言'))
        self.assertEqual(body.h2.string, '分节')
        self.assertIn('font-size:14px', body.img.parent.find_next_sibling()['style'])
        self.assertIn('font-size:16px', body.h2.find_next_sibling()['style'])
        check(self.source, self.output)

    def test_without_opening_title(self):
        soup, _ = self.convert('前言\n\n# 正文中的标题\n\n后文')
        body = soup.select_one('#article-body')
        self.assertTrue(body.get_text(strip=True).startswith('前言'))
        self.assertEqual(body.h1.string, '正文中的标题')

    def test_invalid_citation_and_numbering(self):
        for text in ('正文[1]', '正文[2]\n\n参考资料\n\n2. [甲](https://example.org)',
                     '正文[1]\n\n参考资料\n\n1. [甲](https://example.org)\n3. [乙](https://example.net)'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.convert(text)

    def test_markers_and_missing_images(self):
        for text in ('正文\n\n>>> 删除', '> **批注：** 改写', '![缺图](missing.png)'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.convert(text)

    def test_local_image_relocation_and_table(self):
        (self.root / '配图.png').write_bytes(b'placeholder')
        soup, report = self.convert('# 图片\n\n![图](配图.png)\n\n| 字段 | 数量 |\n| --- | ---: |\n| A | 2 |\n')
        self.assertEqual(soup.img['src'], '../配图.png')
        self.assertEqual(len(soup.select('td')), 2)
        self.assertIn('text-align:right', soup.select('td')[1]['style'])
        self.assertEqual(len(report['local_images_to_upload']), 1)

    def test_stale_and_manually_changed_html(self):
        self.convert('# 原稿\n\n正文')
        self.output.write_text(self.output.read_text().replace('正文', '篡改'), encoding='utf-8')
        with self.assertRaises(ValueError):
            check(self.source, self.output)
        self.convert('# 原稿\n\n正文')
        self.source.write_text('# 原稿\n\n新增内容', encoding='utf-8')
        with self.assertRaises(ValueError):
            check(self.source, self.output)


if __name__ == '__main__':
    unittest.main()
