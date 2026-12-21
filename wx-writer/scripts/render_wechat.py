"""Render Markdown to inline-styled WeChat HTML without changing article text."""
import argparse
import hashlib
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup, NavigableString
from markdown_it import MarkdownIt

P = 'margin:0 0 16px;line-height:1.9;font-size:16px;color:#333333;overflow-wrap:anywhere;'
SMALL = 'font-size:11px;line-height:1.7;color:#666666;'
SUP = 'font-size:10px;line-height:0;vertical-align:super;white-space:nowrap;color:#666666;'
STYLES = {
    'p': P,
    'h1': 'font-size:24px;line-height:1.5;color:#222222;margin:0 0 24px;font-weight:700;',
    'h2': 'font-size:20px;line-height:1.6;color:#b54d12;margin:32px 0 16px;font-weight:700;',
    'h3': 'font-size:17px;line-height:1.7;color:#85421d;margin:26px 0 14px;padding-left:10px;border-left:3px solid #b54d12;font-weight:700;',
    'h4': 'font-size:16px;line-height:1.7;margin:20px 0 12px;color:#333333;font-weight:700;',
    'h5': 'font-size:15px;line-height:1.7;margin:18px 0 12px;color:#333333;font-weight:700;',
    'h6': 'font-size:14px;line-height:1.7;margin:18px 0 12px;color:#333333;font-weight:700;',
    'strong': 'font-weight:700;color:#253e53;',
    'em': 'font-style:italic;',
    's': 'text-decoration:line-through;',
    'a': 'font-size:inherit;color:#365d78;text-decoration:underline;overflow-wrap:anywhere;',
    'code': 'font-size:14px;background:#f3f4f5;padding:1px 3px;color:#333333;overflow-wrap:anywhere;',
    'pre': 'padding:14px;border:1px solid #dddddd;background:#f3f4f5;color:#333333;font-size:13px;line-height:1.7;white-space:pre-wrap;overflow-wrap:anywhere;',
    'blockquote': 'margin:18px 0;padding:0 0 0 14px;border-left:3px solid #cccccc;color:#555555;',
    'table': 'width:100%;border-collapse:collapse;table-layout:fixed;margin:18px 0 24px;font-size:13px;line-height:1.65;color:#333333;',
    'ul': 'margin:0 0 16px;padding-left:22px;',
    'ol': 'margin:0 0 16px;padding-left:22px;',
    'li': 'line-height:1.9;color:#333333;overflow-wrap:anywhere;',
    'hr': 'border:0;border-top:1px solid #dddddd;margin:24px 0;',
    'img': 'max-width:100%;height:auto;display:block;',
}


def normalized(text):
    return re.sub(r'\s+', '', text)


def cjk_strong(state, silent):
    """Allow a Chinese bold phrase ending in punctuation before Chinese text."""
    start = state.pos
    if not state.src.startswith('**', start):
        return False
    end = state.src.find('**', start + 2)
    if end < 0 or end + 2 >= state.posMax:
        return False
    body = state.src[start + 2:end]
    if not body or body[0].isspace() or body[-1] not in '。，；：！？）】”》' or not re.match(r'[\u3400-\u9fff]', state.src[end + 2]):
        return False
    if not silent:
        state.push('strong_open', 'strong', 1)
        children = []
        state.md.inline.parse(body, state.md, state.env, children)
        state.tokens.extend(children)
        state.push('strong_close', 'strong', -1)
    state.pos = end + 2
    return True


def parse_source(source):
    md = MarkdownIt('commonmark', {'html': False}).enable('table')
    md.inline.ruler.before('emphasis', 'cjk_strong', cjk_strong)
    tokens = md.parse(source)
    for token in tokens:
        if token.type == 'inline' and any(
            re.match(r'^\s*(?:>>>|>\s*(?:\*\*)?(?:批注|确认)[：:])', line)
            for line in token.content.splitlines()
        ):
            raise ValueError('Unprocessed editorial annotation')
    # Blockquote markers are removed from inline tokens, so inspect source lines
    # outside code blocks using the parser's line maps.
    code_lines = set()
    for token in tokens:
        if token.type in ('fence', 'code_block') and token.map:
            code_lines.update(range(*token.map))
    for index, line in enumerate(source.splitlines()):
        if index not in code_lines and re.match(r'^\s*(?:>>>|>\s*(?:\*\*)?(?:批注|确认)[：:])', line):
            raise ValueError(f'Editorial marker at line {index + 1}; review before rendering')
    soup = BeautifulSoup(md.renderer.render(tokens, md.options, {}), 'html.parser')
    lists = iter(soup.find_all('ol'))
    for index, token in enumerate(tokens):
        if token.type != 'ordered_list_open':
            continue
        listing = next(lists)
        numbers = []
        for item in tokens[index + 1:]:
            if item.type == 'ordered_list_close' and item.level == token.level:
                break
            if item.type == 'list_item_open' and item.level == token.level + 1:
                raw = source.splitlines()[item.map[0]]
                match = re.match(r'^\s*(\d+)[.)]\s', raw)
                if match:
                    numbers.append(int(match[1]))
        listing['_source_numbers'] = ','.join(str(n) for n in numbers)
    return soup


def render(source_path, output_path):
    source_path, output_path = Path(source_path).resolve(), Path(output_path).resolve()
    source = source_path.read_text(encoding='utf-8')
    soup = parse_source(source)
    reference_nodes, urls, definitions = set(), [], []
    marker = next((n for n in soup.find_all(['p', 'h1', 'h2', 'h3', 'h4'])
                   if n.parent is soup and n.get_text().strip() == '参考资料'), None)
    if marker:
        marker['style'] = P + SMALL
        reference_nodes.add(id(marker))
        ref_list = marker.find_next_sibling()
        if ref_list and ref_list.name == 'ol':
            start = int(ref_list.get('start', 1))
            numbers = [int(n) for n in ref_list.get('_source_numbers', '').split(',') if n]
            if numbers != list(range(1, len(numbers) + 1)):
                raise ValueError(f'Reference source numbering is not continuous: {numbers}')
            for index, item in enumerate(ref_list.find_all('li', recursive=False), start):
                link = item.find('a')
                if not link or item.get_text().strip() != link.get_text().strip():
                    raise ValueError('Each reference must be one numbered Markdown link')
                url = link.get('href', '')
                if urlsplit(url).scheme not in ('http', 'https'):
                    raise ValueError('Reference URL must use HTTP(S)')
                paragraph = soup.new_tag('p', style=P + SMALL + 'margin-bottom:12px;')
                paragraph.append(f'{index}. {link.get_text()}')
                paragraph.append(soup.new_tag('br'))
                address = soup.new_tag('span', style=SMALL + 'overflow-wrap:anywhere;word-break:break-all;')
                address.string = url
                paragraph.append(address)
                reference_nodes.add(id(paragraph))
                ref_list.insert_before(paragraph)
                definitions.append(index)
                urls.append(url)
            ref_list.decompose()
        else:
            raise ValueError('Reference label must be followed by a numbered link list')

    expected = normalized(soup.get_text())
    citations = []
    for node in list(soup.find_all(string=True)):
        if not isinstance(node, NavigableString) or any(
            p.name in ('code', 'pre', 'a') or id(p) in reference_nodes for p in node.parents
        ):
            continue
        chunks = re.split(r'((?:\[\d+\])+)', str(node))
        if len(chunks) == 1:
            continue
        for chunk in chunks:
            if re.fullmatch(r'(?:\[\d+\])+', chunk):
                sup = soup.new_tag('sup', style=SUP)
                sup.string = chunk
                node.insert_before(sup)
                citations.extend(int(n) for n in re.findall(r'\d+', chunk))
            else:
                node.insert_before(NavigableString(chunk))
        node.extract()
    if set(citations) != set(definitions) or definitions != list(range(1, len(definitions) + 1)):
        raise ValueError(f'Citations/references mismatch: {sorted(set(citations))} / {definitions}')

    local_images = []
    for tag in soup.find_all(True):
        tag.attrs.pop('_source_numbers', None)
        if id(tag) not in reference_nodes and tag.name in STYLES:
            tag['style'] = STYLES[tag.name]
        if tag.name in ('td', 'th'):
            align = tag.get('style', '').split(':')[-1].strip() if tag.has_attr('style') else 'left'
            if align not in ('left', 'right', 'center'):
                align = 'left'
            tag['style'] = f'padding:9px 6px;border:1px solid #d8dcdf;text-align:{align};vertical-align:top;background:{"#f2f4f5" if tag.name == "th" else "#ffffff"};overflow-wrap:anywhere;font-weight:{700 if tag.name == "th" else 400};'
        if tag.name == 'code' and tag.parent.name == 'pre':
            tag['style'] = 'font:inherit;color:inherit;white-space:inherit;'
            tag.attrs.pop('class', None)
        if tag.name == 'img':
            src = tag.get('src', '')
            parts = urlsplit(src)
            if parts.scheme not in ('http', 'https'):
                if parts.scheme or parts.netloc:
                    raise ValueError(f'Unsupported image URL: {src}')
                path = (source_path.parent / unquote(parts.path)).resolve()
                if not path.is_file():
                    raise ValueError(f'Missing image: {path}')
                tag['src'] = Path(os.path.relpath(path, output_path.parent)).as_posix()
                local_images.append(str(path))

    # Flatten only simple bold-led lists; complex/nested lists retain their structure.
    for listing in list(soup.find_all(['ul', 'ol'])):
        if listing.parent is None or listing.find(['ul', 'ol']):
            continue
        items = listing.find_all('li', recursive=False)
        simple = all(not item.find(['pre', 'blockquote', 'table']) and len(item.find_all('p', recursive=False)) <= 1 for item in items)
        if not simple or not any(item.find('strong') for item in items):
            continue
        start = int(listing.get('start', 1))
        for index, item in enumerate(items, start):
            paragraph = soup.new_tag('p', style=P + 'padding-left:22px;text-indent:-22px;margin-bottom:12px;')
            prefix = f'{index}. ' if listing.name == 'ol' else '• '
            paragraph.append(prefix)
            content = item.find('p', recursive=False) or item
            for child in list(content.contents):
                paragraph.append(child.extract())
            listing.insert_before(paragraph)
        listing.decompose()
    # List markers are generated presentation; ignore them only in the text comparison.
    compare = BeautifulSoup(str(soup), 'html.parser')
    for paragraph in compare.find_all('p'):
        if 'text-indent:-22px' in paragraph.get('style', '') and paragraph.contents:
            paragraph.contents[0].extract()
    if normalized(compare.get_text()) != expected:
        raise ValueError('Text changed while applying styles')
    for strong in soup.find_all('strong'):
        strong.name = 'span'
    if soup.select('script, style, [class]'):
        raise ValueError('Unexpected script/style/class in output')
    heading = soup.find('h1')
    title = heading.get_text() if heading else source_path.stem
    document = BeautifulSoup('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head><body style="margin:0;background:#ffffff;"></body></html>', 'html.parser')
    title_tag = document.new_tag('title')
    title_tag.string = title
    document.head.append(title_tag)
    section = document.new_tag('section', style='max-width:677px;margin:0 auto;padding:24px 16px;background:#ffffff;color:#333333;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,PingFang SC,Microsoft YaHei,sans-serif;letter-spacing:0;')
    # 图注使用独立图片后的普通段落，保留标题、列表和正文小节的样式。
    for image in soup.find_all('img'):
        paragraph = image.parent
        if paragraph.name != 'p' or paragraph.get_text(strip=True) or len(paragraph.find_all(True)) != 1:
            continue
        caption = paragraph.find_next_sibling()
        if not caption or caption.name != 'p' or id(caption) in reference_nodes:
            continue
        if not caption.get_text(strip=True) or caption.find(['img', 'span', 'code', 'br']) or 'text-indent:' in caption.get('style', ''):
            continue
        paragraph['style'] = 'margin:0 0 6px;line-height:0;'
        caption['style'] = 'margin:0 0 22px;font-size:14px;line-height:1.6;color:#626262;overflow-wrap:anywhere;'

    # 仅把开篇的一级标题留在预览区，正文中后续出现的标题仍可复制。
    first = soup.find(True, recursive=False)
    if first is not None and first.name == 'h1':
        first['style'] = first['style'].replace('margin:0 0 24px;', 'margin:0;')
        section.append(first.extract())
    controls_path = Path(__file__).resolve().parent.parent / 'assets' / 'copy-tools.html'
    controls = BeautifulSoup(controls_path.read_text(encoding='utf-8'), 'html.parser')
    document.head.append(controls.style.extract())
    section.append(controls.find(id='copy-tools').extract())
    content = document.new_tag('section', id='article-body', style='color:#333333;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,PingFang SC,Microsoft YaHei,sans-serif;letter-spacing:0;')
    for child in list(soup.contents):
        content.append(child.extract())
    section.append(content)
    document.body.append(section)
    document.body.append(controls.script.extract())
    digest = hashlib.sha256(source.encode()).hexdigest()
    meta = document.new_tag('meta', attrs={'name': 'wx-writer-source-sha256', 'content': digest})
    document.head.append(meta)
    return str(document), {'source_sha256': digest, 'references': len(urls), 'reference_urls': urls,
                           'local_images_to_upload': local_images}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('markdown', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    output = args.output or args.markdown.with_suffix('.html')
    document, report = render(args.markdown, output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(document, encoding='utf-8')
    print(f'Rendered {output}: {report}')


if __name__ == '__main__':
    main()
