"""Verify publication dates in both compact list modes with fixture data."""
import base64
import os
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from xangi_feed.server import Server
from xangi_feed.store import Store


def main():
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        store = Store(Path(directory) / 'fixture.db', seed=False)
        publisher = '長い配信元の名前' * 12
        source = store.source(store.add_source(publisher, 'https://example.org/feed', 'rss'))
        updated = datetime.fromisoformat('2025-07-09T12:00:00+00:00').timestamp()
        store.ingest(source, [
            {'url': 'https://example.org/dated', 'title': '公開日あり', 'summary': '記事の概要',
             'published': datetime.fromisoformat('2024-12-31T16:00:00+00:00').timestamp(),
             'updated': updated, 'topics': []},
            {'url': 'https://example.org/undated', 'title': '公開日なし', 'summary': '',
             'published': None, 'updated': updated, 'topics': []},
        ])
        token = 'fixture'
        server = Server(store, token)
        png = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jK7sAAAAASUVORK5CYII='
        )

        def fetch_preview(url, maximum):
            if url.endswith('/thumbnail.png'):
                return png
            return b'<meta property="og:image" content="/thumbnail.png">'

        server.previews.fetcher = fetch_preview
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            browser = playwright.chromium.launch(executable_path=os.environ.get('CHROMIUM_EXECUTABLE'))
            for width in [1280, 393, 360]:
                context = browser.new_context(
                    viewport={'width': width, 'height': 800}, timezone_id='Asia/Tokyo',
                    extra_http_headers={'Authorization': f'Bearer {token}'},
                )
                page = context.new_page()
                page.goto(f'http://127.0.0.1:{server.server_port}/')
                dated = page.locator('#feed article').filter(has_text='公開日あり')
                undated = page.locator('#feed article').filter(has_text='公開日なし')
                expect(dated.locator('.news-top')).to_contain_text('更新 7月9日')
                for mode in ['summary', 'titles']:
                    page.locator('#list-display').select_option(mode)
                    publication_date = dated.get_by_text('公開 2025年1月1日', exact=True)
                    expect(publication_date).to_be_visible()
                    expect(undated.get_by_text('公開日不明', exact=True)).to_be_visible()
                    expect(dated.get_by_role('button', name='記事の詳細')).to_be_visible()
                    if mode == 'summary':
                        expect(dated.get_by_text('記事の概要', exact=True)).to_be_visible()
                        expect(dated.locator('.compact-news-source')).to_contain_text(publisher)
                        expect(dated.locator('.list-thumbnail img')).to_be_visible()
                    else:
                        expect(dated.get_by_text('記事の概要', exact=True)).to_have_count(0)
                        expect(dated.locator('.list-thumbnail')).to_have_count(0)
                    assert publication_date.evaluate('(node) => node.scrollWidth <= node.parentElement.clientWidth')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.reload()
                expect(page.locator('#list-display')).to_have_value('titles')
                expect(dated.get_by_text('公開 2025年1月1日', exact=True)).to_be_visible()
                context.close()
                print(f'{width}px: both compact modes show publication dates, including unknown dates')
            browser.close()
        finally:
            server.shutdown()
            server.server_close()
            worker.join()
            store.close()


if __name__ == '__main__':
    main()
