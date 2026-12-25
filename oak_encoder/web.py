"""Read-only HTTP status. No database or media mounts needed."""
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = Path(__file__).with_name('index.html').read_bytes()
REPORT = Path('/status/status.json')


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.partition('?')[0]
        if path == '/':
            data, typ = PAGE, 'text/html; charset=utf-8'
        elif path == '/status.json':
            try:
                status = json.loads(REPORT.read_text())
                if status['state'] not in ('review', 'complete', 'stopped') and time.time()-status['updated']>155:
                    status.update(state='stale', reason='No recent heartbeat from the encoder')
            except (OSError, ValueError, KeyError):
                status = {'state':'starting'}
            data, typ = json.dumps(status).encode(), 'application/json'
        elif path == '/health':
            data, typ = b'ok', 'text/plain'
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header('Content-Type', typ)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self,*_):
        pass


if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0',8080),Handler).serve_forever()
