"""Verify a rendered article against Markdown, optionally checking browser layout."""
import argparse
import json
from pathlib import Path
import shutil

from bs4 import BeautifulSoup
from render_wechat import render


def check(markdown, html_path, browser=False, executable=None, out=None):
    html_path = Path(html_path).resolve()
    expected, report = render(markdown, html_path)
    actual = html_path.read_text(encoding='utf-8')
    if BeautifulSoup(actual, 'html.parser') != BeautifulSoup(expected, 'html.parser'):
        raise ValueError('HTML differs from current Markdown rendering; regenerate it')
    soup = BeautifulSoup(actual, 'html.parser')
    for url in report['reference_urls']:
        if url not in soup.section.get_text():
            raise ValueError(f'Invisible reference URL: {url}')
    report.update({'static_check': 'passed', 'browser_check': 'not_run',
                   'wechat_paste_check': 'not_run'})
    if browser:
        from playwright.sync_api import sync_playwright
        out = Path(out or html_path.parent / 'preview-checks')
        out.mkdir(parents=True, exist_ok=True)
        executable = executable or shutil.which('chromium') or shutil.which('google-chrome')
        mac_chrome = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
        if not executable and mac_chrome.exists():
            executable = str(mac_chrome)
        report['viewports'] = []
        with sync_playwright() as p:
            launch = {'headless': True}
            if executable:
                launch['executable_path'] = executable
            engine = p.chromium.launch(**launch)
            try:
                for width in (390, 1280):
                    page = engine.new_page(viewport={'width': width, 'height': 900})
                    page.goto(html_path.as_uri())
                    page.evaluate('async () => { await document.fonts.ready; await Promise.all([...document.images].map(i => i.decode())); }')
                    measurement = page.evaluate('''() => ({
                      width:innerWidth, documentWidth:document.documentElement.scrollWidth,
                      images:[...document.images].map(i=>({loaded:i.complete&&i.naturalWidth>0})),
                      citations:[...document.querySelectorAll('sup')].map(e=>({size:getComputedStyle(e).fontSize, align:getComputedStyle(e).verticalAlign})),
                      references:[...document.querySelectorAll('p>span')].filter(e=>/^https?:\\/\\//.test(e.textContent)).map(e=>({url:e.textContent,size:getComputedStyle(e).fontSize})),
                      overflow:[...document.querySelectorAll('p,h1,h2,h3,td,th,pre')].filter(e=>e.scrollWidth>e.clientWidth+1).map(e=>e.textContent.slice(0,80))
                    })''')
                    if measurement['documentWidth'] > width or measurement['overflow']:
                        raise ValueError(f'Layout overflow: {measurement}')
                    if not all(i['loaded'] for i in measurement['images']):
                        raise ValueError('Image failed to load')
                    if not all(c['size'] == '10px' and c['align'] == 'super' for c in measurement['citations']):
                        raise ValueError('Citation styling changed')
                    refs = measurement['references']
                    if [r['url'] for r in refs] != report['reference_urls'] or not all(r['size'] == '11px' for r in refs):
                        raise ValueError('Reference URL content/style changed')
                    page.screenshot(path=str(out / f'{html_path.stem}-{width}.png'), full_page=True)
                    report['viewports'].append(measurement)
                    page.close()
            finally:
                engine.close()
        report['browser_check'] = 'passed'
        (out / 'layout-results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('markdown', type=Path)
    parser.add_argument('--html', type=Path)
    parser.add_argument('--browser', action='store_true')
    parser.add_argument('--executable')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    print(json.dumps(check(args.markdown, args.html or args.markdown.with_suffix('.html'),
                           args.browser, args.executable, args.out), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
