"""Check startup with a saved view and delayed independent APIs."""
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from statistics import median
from unittest.mock import Mock

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from xangi_feed.server import Server
from xangi_feed.store import Store


def main():
    baseline = '--baseline' in sys.argv
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as playwright:
        store = Store(Path(tmp) / 'feed.db', seed=False)
        store.save_settings({'enabled': False, 'show_link_previews': False})
        alpha = store.add_article({'title': 'Wanted article', 'url': 'https://example.org/wanted'})[0]
        store.add_article({'title': 'Other article', 'url': 'https://example.org/other'})
        store.ensure_custom_views()
        selected = store.custom_filter('preset-recommended')
        selected.update(search='Wanted', sort='published')
        store.save_custom_filter(selected)
        server = Server(store, 'fixture', host=Mock(configured=False))
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            browser = playwright.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE'))
            for width in (1280, 393):
                timings = []
                for attempt in range(4):
                    retry = attempt == 3 and not baseline
                    page = browser.new_page(viewport={'width': width, 'height': 900},
                                            extra_http_headers={'Authorization': 'Bearer fixture'})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.add_init_script('''(() => {
                      const original = window.fetch;
                      const delays = {'/api/health': 700, '/api/views': 120, '/api/items': 120,
                                      '/api/filter-options': 170, '/api/sources': 170};
                      window.startupLog = [];
                      window.startupErrors = [];
                      let failItems = RETRY;
                      window.addEventListener('unhandledrejection', event => startupErrors.push(String(event.reason)));
                      window.fetch = async (...args) => {
                        const path = new URL(args[0]).pathname;
                        const sample = {path, start: performance.now()};
                        startupLog.push(sample);
                        await new Promise(resolve => setTimeout(resolve, delays[path] || 0));
                        const result = path === '/api/items' && failItems
                          ? (failItems = false, new Response(JSON.stringify({error: 'temporary fixture error'}), {status: 503}))
                          : await original(...args);
                        sample.end = performance.now();
                        return result;
                      };
                      document.addEventListener('DOMContentLoaded', () => {
                        const feed = document.querySelector('#feed');
                        const observer = new MutationObserver(() => {
                          if (!feed.querySelector('article.news')) return;
                          window.firstArticle = performance.now();
                          observer.disconnect();
                        });
                        observer.observe(feed, {childList: true});
                      });
                    })();'''.replace('RETRY', json.dumps(retry)))
                    page.goto(f'http://127.0.0.1:{server.server_port}/')
                    card = page.locator('#feed .news')
                    expect(card).to_have_count(1)
                    expect(card).to_have_attribute('data-id', alpha['id'])
                    expect(page.locator('#sort')).to_have_value('published')
                    elapsed = page.evaluate('window.firstArticle')
                    page.wait_for_function("() => startupLog.find(call => call.path === '/api/health')?.end")
                    log = page.evaluate('window.startupLog')
                    list_requests = [call for call in log if call['path'] == '/api/items']
                    assert len(list_requests) == (2 if retry else 1), log
                    if not baseline and not retry:
                        health = next(call for call in log if call['path'] == '/api/health')
                        assert elapsed < health['end'], log
                        assert not any(call['path'] == '/api/recommendations' for call in log)
                    assert not errors and not page.evaluate('window.startupErrors'), errors
                    if not retry:
                        timings.append(round(elapsed, 1))
                    page.close()
                print(json.dumps({'width': width, 'median_ms': median(timings), 'samples_ms': timings,
                                  'temporary_list_failure_retried': not baseline}), flush=True)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()
            store.close()


if __name__ == '__main__':
    main()
