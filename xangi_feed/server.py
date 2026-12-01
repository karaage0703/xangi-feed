import argparse
import base64
import hashlib
import hmac
import json
import os
import signal
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .service import Collector, Discussions, HostClient
from .store import Store, RECOMMENDATION_DEFAULTS
from .feeds import TOPICS
from .enrichment import Enricher
from .adapters import options as adapter_options
from .skill_saves import SkillSaves
from .article import ArticleImporter
from .recommendation import search_evidence
from .discovery import Discovery
from .link_preview import LinkPreviews

PUBLIC = Path(__file__).resolve().parent.parent / "public"
# The host's /ui permits this fixed inline handoff and injects the service base.
# Hash contents stay data; neither a URL nor an action is evaluated from them.
ENTRY_SCRIPT = """(function(){if(location.hash.indexOf('#url=')!==0)return;var target=new URL('capture',document.baseURI);target.hash=location.hash;location.replace(target.href);})()"""


def asset_hash(source):
    return base64.b64encode(hashlib.sha256(source.encode()).digest()).decode()


ENTRY_SCRIPT_HASH = asset_hash(ENTRY_SCRIPT)


def entry_document(initial=None):
    """Inline trusted assets because the xangi UI proxy blocks external scripts and styles."""
    html = (PUBLIC / 'index.html').read_text(encoding='utf-8')
    style = (PUBLIC / 'style.css').read_text(encoding='utf-8')
    app = (PUBLIC / 'app.js').read_text(encoding='utf-8')
    settings = (PUBLIC / 'bookmarklet-settings.js').read_text(encoding='utf-8')
    core = (PUBLIC / 'capture-core.js').read_text(encoding='utf-8')
    bookmarklet = settings.replace("import {makeBookmarklet} from './capture-core.js';", core, 1)
    if '</style' in style.lower() or any('</script' in code.lower() for code in (app, bookmarklet)):
        raise ValueError('入口ページに埋め込めないアセットです')
    # The host injects its service base first. Direct /entry uses the local root.
    html = html.replace('<head>', '<head><base href="./">', 1)
    html = html.replace('<link rel="stylesheet" href="style.css">', '<style>' + style + '</style>')
    html = html.replace('<script src="app.js" defer></script>', '<script>' + ENTRY_SCRIPT + '</script>')
    html = html.replace('<script type="module" src="bookmarklet-settings.js"></script>', '')
    data = json.dumps(initial, ensure_ascii=False).replace('<', '\\u003c')
    html = html.replace('</body>', '<script id="feed-initial-data" type="application/json">' + data +
                        '</script><script id="feed-entry">' + app +
                        '</script><script type="module">' + bookmarklet + '</script></body>')
    return html.encode(), (ENTRY_SCRIPT_HASH, asset_hash(app), asset_hash(bookmarklet)), asset_hash(style)



class Server(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, store, token, host=None, collector=None):
        self.store, self.token = store, token
        self.host = host or HostClient()
        self.collector = collector or Collector(store)
        self.discovery = Discovery(store, self.host)
        self.discussions = Discussions(store, self.host)
        self.enricher = Enricher(store, self.host)
        self.saving = SkillSaves(store, self.host)
        self.previews = LinkPreviews(store)
        self.articles = ArticleImporter(store)
        self.articles.on_complete = lambda item: self.enricher.enqueue([item], retry=True)
        self.collector.on_complete = self.enricher.automatic
        super().__init__(("127.0.0.1", 0), Handler)

    def server_close(self):
        self.previews.close()
        self.discovery.close()
        self.articles.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = "xangi-feed/0.1"

    def log_message(self, *_args):
        pass

    def send(self, status, data, content_type="application/json; charset=utf-8", script_hashes=(), style_hash=None):
        raw = json.dumps(data, ensure_ascii=False).encode() if content_type.startswith("application/json") else data
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        script_policy = "script-src 'self'" + ''.join(f" 'sha256-{value}'" for value in script_hashes)
        style_policy = "style-src 'self'" + (f" 'sha256-{style_hash}'" if style_hash else '')
        self.send_header("Content-Security-Policy", f"default-src 'self'; {script_policy}; {style_policy}; img-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'self'")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.handle_request(False)

    def do_POST(self):
        self.handle_request(True)

    def prepare_list(self, result, enqueue=True):
        cached = self.server.previews.cached_for(result['items'])
        for item in result['items']:
            if item['id'] in cached:
                item['link_preview'] = cached[item['id']]
        if enqueue:
            self.server.enricher.enqueue(result['items'][:50])
        return result

    def startup_data(self, enqueue=True, limit=50):
        store = self.server.store
        views = store.ensure_custom_views()
        first = self.prepare_list(store.list_items(custom_filter=views[0]['id'], limit=limit), enqueue) if views else None
        return {'views': {'filters': views}, 'first': first, 'sources': {'sources': store.sources()},
                'options': {'topics': list(TOPICS), 'tags': store.tag_options()}}

    def handle_request(self, mutation):
        expected = "Bearer " + self.server.token
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected.encode()):
            self.send(401, {"error": "認証が必要です"})
            return
        if mutation and self.headers.get("Sec-Fetch-Site") == "cross-site":
            self.send(403, {"error": "異なるサイトからの操作は拒否しました"})
            return
        path = urlsplit(self.path).path.rstrip("/") or "/"
        query = parse_qs(urlsplit(self.path).query)
        try:
            if mutation:
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    self.send(415, {"error": "application/jsonが必要です"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    self.send(413, {"error": "リクエストサイズが不正です"})
                    return
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("JSON objectが必要です")
            else:
                data = {}
            store = self.server.store
            if not mutation and path == "/entry":
                try:
                    initial = self.startup_data(enqueue=False, limit=10)
                except (KeyError, ValueError, sqlite3.Error):
                    initial = None
                if initial and initial['first']:
                    for item in initial['first']['items']:
                        # The detail endpoint supplies the captured article body.
                        item.pop('content_text', None)
                html, script_hashes, style_hash = entry_document(initial)
                self.send(200, html, "text/html; charset=utf-8", script_hashes, style_hash)
            elif not mutation and path in {"/", "/ui", "/app.js", "/style.css", "/capture", "/capture.js", "/capture-core.js", "/capture.css", "/bookmarklet-settings.js"}:
                name = {"/": "index.html", "/ui": "index.html", "/capture": "capture.html"}.get(path, path[1:])
                mime = {"index.html": "text/html; charset=utf-8", "app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8", "capture.html": "text/html; charset=utf-8", "capture.js": "text/javascript; charset=utf-8", "capture-core.js": "text/javascript; charset=utf-8", "capture.css": "text/css; charset=utf-8", "bookmarklet-settings.js": "text/javascript; charset=utf-8"}[name]
                self.send(200, (PUBLIC / name).read_bytes(), mime)
            elif not mutation and path == "/api/health":
                self.send(200, {"id": "xangi-feed", "version": "0.1.0", "ready": True,
                                "show_link_previews": store.settings()["show_link_previews"],
                                "capabilities": ["xangi-feed.manage"], "collector": self.server.collector.status(),
                                "enrichment": self.server.enricher.status(),
                                "discussion_available": self.server.host.configured, "save_revision": self.server.saving.revision})
            elif not mutation and path == '/api/discovery':
                self.send(200, self.server.discovery.status())
            elif mutation and path == '/api/discovery/refresh':
                started = self.server.discovery.request_refresh()
                self.send(202 if started else 200, self.server.discovery.status())
            elif not mutation and path == '/api/analyses':
                ids = query.get('id', [])
                if not 1 <= len(ids) <= 100 or any(not item_id or len(item_id) > 128 for item_id in ids):
                    raise ValueError('解説を取得する記事は1〜100件で指定してください')
                self.send(200, {'analyses': store.current_analyses(ids)})
            elif not mutation and path == '/api/startup':
                self.send(200, self.startup_data())
            elif mutation and path == '/api/startup':
                ids = data.get('ids')
                if set(data) != {'ids'} or not isinstance(ids, list) or not 1 <= len(ids) <= 50 or any(
                    not isinstance(item_id, str) or not 1 <= len(item_id) <= 128 for item_id in ids
                ):
                    raise ValueError('初回表示の記事IDを1〜50件で指定してください')
                with store.lock:
                    placeholders = ','.join('?' for _ in ids)
                    items = [dict(row) for row in store.db.execute(
                        'SELECT id,title,summary,content_text,content_origin FROM items WHERE id IN (' + placeholders + ')', ids)]
                self.send(200, {'queued': self.server.enricher.enqueue(items)})
            elif not mutation and path == "/api/items":
                one = lambda key, default="": query.get(key, [default])[0]
                limit = max(1, min(100, int(one("limit", "50"))))
                offset = max(0, int(one("offset", "0")))
                result = store.list_items(one("tab", "recommended"), one("kind"), one("q")[:200], one("source"), limit, offset, sort=one('sort') or None, topics=query.get('topic', []), tags=query.get('tag', []), kinds=query.get('kind', []), custom_filter=one('custom_filter'), search_query=one('search')[:200], exclude_ids=query.get('exclude_id', []), sidebar_source=one('sidebar_source'))
                self.send(200, self.prepare_list(result))
            elif not mutation and path == '/api/views/source-ids':
                view_id = query.get('id', [''])[0]
                if not view_id:
                    raise ValueError('一覧を指定してください')
                self.send(200, store.list_items(custom_filter=view_id, source_ids_only=True))
            elif not mutation and path == '/api/views':
                self.send(200, {'filters': store.ensure_custom_views()})
            elif mutation and path == '/api/views/rename':
                if set(data) != {'id', 'name'}:
                    raise ValueError('一覧IDと名前を指定してください')
                self.send(200, {'filter': store.rename_custom_view(data['id'], data['name'])})
            elif mutation and path == '/api/views/save':
                self.send(200, {'filter': store.save_view(data)})
            elif not mutation and path == '/api/custom-filters':
                self.send(200, {'filters': store.custom_filters(), 'default_classification': store.default_custom_classification()})
            elif mutation and path == '/api/custom-filters':
                self.send(200, store.save_custom_filter(data))
            elif mutation and path == '/api/custom-filters/classification':
                self.send(200, store.save_custom_classification(data))
            elif mutation and path == '/api/custom-filters/reorder':
                if set(data) != {'ids'}:
                    raise ValueError('タブのID一覧を指定してください')
                self.send(200, {'filters': store.reorder_custom_filters(data['ids'])})
            elif mutation and path == '/api/custom-filters/delete':
                if set(data) != {'id', 'confirm'} or data.get('confirm') is not True:
                    raise ValueError('削除の確認が必要です')
                store.delete_custom_filter(data['id'])
                self.send(200, {'deleted': True})
            elif not mutation and path == '/api/recommendations':
                settings = store.settings()
                self.send(200, {key: settings[key] for key in RECOMMENDATION_DEFAULTS})
            elif not mutation and path == '/api/filter-options':
                self.send(200, {'topics': list(TOPICS), 'tags': store.tag_options()})
            elif mutation and path == '/api/tags/delete':
                if set(data) != {'name', 'confirm'} or data.get('confirm') is not True:
                    raise ValueError('タグをすべての記事から削除する確認が必要です')
                store.delete_tag(data['name'])
                self.send(200, {'deleted': True})
            elif not mutation and path == '/api/settings':
                default_backend = {}
                try:
                    agents = self.server.host.agents() if self.server.host.configured else []
                    agent_error = None
                except Exception:
                    agents, agent_error = [], 'AIの候補を取得できません。現在の担当のまま停止・設定保存はできます。'
                if self.server.host.configured and hasattr(self.server.host, 'default_backend'):
                    try:
                        default_backend = self.server.host.default_backend()
                    except Exception:
                        agent_error = agent_error or '本体の既定担当を取得できません。接続先を確認してください。'
                self.send(200, {**store.settings(), 'host_url': getattr(self.server.host, 'base_url', ''), 'ai_mode': 'direct' if os.environ.get('XANGI_FEED_DIRECT_LLM') == '1' else 'host', 'default_backend': default_backend, 'save_mode': 'skill', 'save_available': self.server.host.configured, 'agent_error': agent_error, 'agents': [
                    {'id': a['id'], 'name': a['name'], 'backend': a.get('backend', ''),
                     'model': a.get('model', ''), 'available': a.get('available', True)} for a in agents]})
            elif not mutation and path == '/api/discussion-options':
                agents = self.server.host.agents() if self.server.host.configured else []
                self.send(200, {'default_agent_id': self.server.host.agent_id, 'project_id': None, 'agents': [
                    {'id': a['id'], 'name': a['name'], 'model': a.get('model', ''), 'available': a.get('available', True)} for a in agents]})
            elif mutation and path == '/api/settings':
                if data.get('agent_id') and data['agent_id'] != store.settings()['agent_id'] and data['agent_id'] not in {a['id'] for a in self.server.host.agents() if a.get('available', True)}:
                    raise ValueError('登録済みのエージェントを選んでください')
                if data.get('save_agent_id') and data['save_agent_id'] not in {a['id'] for a in self.server.host.agents() if a.get('available', True)}:
                    raise ValueError('利用できる保存担当AIを選んでください')
                previous = store.settings()
                settings = store.save_settings(data)
                if any(settings[key] != previous[key] for key in ['discovery_prompt', 'discovery_use_personal_context']):
                    self.server.discovery.request_refresh()
                elif settings['discovery_enabled'] and {'discovery_enabled', 'discovery_interval_hours'} & data.keys():
                    self.server.discovery.trigger()
                if {'enabled', 'agent_id'} & data.keys():
                    self.server.enricher.restore_pending()
                self.send(200, settings)
            elif mutation and path == '/api/items':
                background = data.pop('background', False)
                if type(background) is not bool:
                    raise ValueError('backgroundはbooleanです')
                if background:
                    item, created = store.add_article(data)
                    if item['content_origin'] in {'manual', 'discovery'} and not item.get('content_text'):
                        item = self.server.articles.start(item['id'])
                else:
                    item, created = self.server.articles.add(data)
                if item.get('fetch_state') != 'fetching' and (item['summary'] or item.get('content_text')):
                    self.server.enricher.enqueue([item])
                self.send(201 if created else 200, {'item': item, 'created': created})
            elif not mutation and path == "/api/sources":
                self.send(200, {"sources": store.sources()})
            elif not mutation and path == '/api/source-adapters':
                self.send(200, {'adapters': adapter_options()})
            elif not mutation and path == "/api/profile":
                self.send(200, store.profile())
            elif mutation and path == "/api/sources":
                source_id = store.add_source(data.get("name"), data.get("url", ""), data.get("kind", "rss"), data.get('adapter', 'rss'))
                self.send(201, store.source(source_id))
            elif mutation and path.startswith('/api/sources/') and path.endswith('/delete'):
                parts = path.split('/')
                if len(parts) != 5 or set(data) != {'confirm'} or data.get('confirm') is not True:
                    raise ValueError('配信元を削除する確認が必要です')
                store.delete_source(int(parts[3]))
                self.send(200, {'deleted': True})
            elif mutation and path.startswith("/api/sources/"):
                source_id = int(path.split("/")[-1])
                if type(data.get("enabled")) is not bool:
                    raise ValueError("enabledはbooleanです")
                store.enable_source(source_id, data["enabled"])
                self.send(200, store.source(source_id))
            elif mutation and path == "/api/refresh":
                started = self.server.collector.trigger()
                self.send(202, {"started": started, **self.server.collector.status()})
            elif mutation and path == "/api/profile/reset":
                if data.get("confirm") is not True:
                    raise ValueError("評価をリセットする確認が必要です")
                store.reset_profile()
                self.send(200, store.profile())
            elif path.startswith("/api/items/"):
                parts = path.split("/")
                if not mutation and len(parts) == 4:
                    item = store.item(parts[3])
                    cached = self.server.previews.cached_for([item])
                    if item['id'] in cached: item['link_preview'] = cached[item['id']]
                    self.send(200, item)
                elif not mutation and len(parts) == 5 and parts[4] == 'preview':
                    self.send(200, self.server.previews.request(parts[3]))
                elif not mutation and len(parts) == 6 and parts[4:] == ['preview', 'image']:
                    image, mime = self.server.previews.image(parts[3])
                    self.send(200, image, mime)
                elif not mutation and len(parts) == 5 and parts[4] == 'evidence':
                    self.send(200, search_evidence(self.server.host, store.item(parts[3])))
                elif mutation and len(parts) == 5 and parts[4] == 'open':
                    if data:
                        raise ValueError('リンク読了は保存済み設定に従います。追加オプションは不要です')
                    self.send(200, store.open_item(parts[3]))
                elif mutation and len(parts) == 5 and parts[4] == "react":
                    view_id = query.get('custom_filter', [''])[0]
                    search = query.get('search', [''])[0]
                    sidebar_source = query.get('sidebar_source', [''])[0]
                    if len(search) > 200:
                        raise ValueError('検索語は200文字以内です')
                    with store.transaction():
                        if view_id:
                            store.custom_filter(view_id)
                        item = store.react(parts[3], data)
                        if view_id:
                            item['view_matches'] = bool(store.list_items(custom_filter=view_id, search_query=search, sidebar_source=sidebar_source, only_ids=[parts[3]], limit=1, preference_topics=item['preference_weights'])['total'])
                    self.send(200, item)
                elif mutation and len(parts) == 5 and parts[4] == 'tags':
                    if len(data) != 1 or next(iter(data)) not in {'add', 'remove'}:
                        raise ValueError('addまたはremoveを一つ指定してください')
                    operation = next(iter(data))
                    self.send(200, store.change_tag(parts[3], operation, data[operation]))
                elif mutation and len(parts) == 5 and parts[4] == 'fetch':
                    if data.keys() - {'background'} or type(data.get('background', False)) is not bool:
                        raise ValueError('backgroundはbooleanです')
                    item = self.server.articles.start(parts[3]) if data.get('background') else self.server.articles.fetch(parts[3])
                    if item.get('fetch_state') != 'fetching' and (item['summary'] or item.get('content_text')):
                        self.server.enricher.enqueue([item], retry=True)
                    self.send(200, item)
                elif mutation and len(parts) == 5 and parts[4] == 'note':
                    if set(data) != {'note'}:
                        raise ValueError('noteだけを指定してください')
                    self.send(200, store.save_note(parts[3], data['note']))
                elif mutation and len(parts) == 5 and parts[4] == 'save':
                    if data.keys() != {'confirm', 'request_id'} or data.get('confirm') is not True:
                        raise ValueError('保存AIへ依頼する確認とrequest_idが必要です')
                    self.send(200, self.server.saving.request(parts[3], data['request_id']))
                elif mutation and len(parts) == 5 and parts[4] == 'save-result':
                    self.send(200, self.server.saving.report(parts[3], data))
                elif mutation and len(parts) == 5 and parts[4] == "discuss":
                    if data.keys() - {'prompt', 'agent_id', 'new_conversation', 'request_id'}:
                        raise ValueError('未対応の議論オプションです')
                    self.send(200, self.server.discussions.open(parts[3], **data))
                elif mutation and len(parts) == 5 and parts[4] == 'analyze':
                    item = store.item(parts[3])
                    queued = self.server.enricher.enqueue([item], retry=True)
                    if not queued:
                        raise ValueError('AI設定が未完了か、解説を処理中です。「配信元・好み」で確認してください')
                    self.send(202, {'queued': queued})
                else:
                    self.send(404, {"error": "見つかりません"})
            else:
                self.send(404, {"error": "見つかりません"})
        except KeyError as error:
            self.send(404, {"error": str(error)})
        except sqlite3.IntegrityError:
            self.send(409, {"error": "この配信元は登録済みです"})
        except (ValueError, TypeError, AttributeError) as error:
            self.send(400, {"error": str(error)})
        except Exception as error:
            # Do not return host credentials or potentially sensitive request headers.
            print(f"request failed: {type(error).__name__}", file=sys.stderr)
            self.send(502, {"error": "処理に失敗しました。配信元の状態またはxangi接続を確認してください"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["serve"])
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    args = parser.parse_args()
    token = os.environ.get("XANGI_EXTENSION_AUTH_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("xangiから起動してください: XANGI_EXTENSION_AUTH_TOKEN is required")
    workspace = args.workspace.resolve()
    host = HostClient(os.environ.get("XANGI_URL") or os.environ.get("XANGI_EXTENSION_HOST_URL", ""),
                      os.environ.get("XANGI_TOKEN") or os.environ.get("XANGI_EVEN_TERMINAL_TOKEN", ""),
                      os.environ.get("XANGI_FEED_AGENT_ID", ""))
    store = Store(workspace / '.xangi-feed' / 'feed.sqlite3')
    server = Server(store, token, host)
    stopping = threading.Event()

    def stop(*_):
        stopping.set()

    def parent_watch():
        sys.stdin.buffer.read()
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=parent_watch, daemon=True).start()
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    print(json.dumps({"schemaVersion": 2, "event": "ready", "id": "xangi-feed",
                      "baseUrl": f"http://127.0.0.1:{server.server_port}", "workspace": str(workspace)}), flush=True)
    server.enricher.start()
    server.collector.start()
    server.discovery.start()
    stopping.wait()
    server.shutdown()
    worker.join()
    server.server_close()
    server.collector.close()
    server.enricher.close()
    store.close()


if __name__ == "__main__":
    main()
