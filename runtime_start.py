"""Run the workshop HTTP entry point with a readiness check."""
import argparse
from http.server import HTTPServer

from issue.http import build_request_handler, initialize_workspace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host', choices=['127.0.0.1'])
    parser.add_argument('port', type=int)
    parser.add_argument('workspace')
    args = parser.parse_args()
    handler = build_request_handler(initialize_workspace(args.workspace))

    class RuntimeHandler(handler):
        def do_GET(self):
            if self.path == '/health':
                self._reply(200, {'status': 'ready'})
            else:
                self._reply(404, {'error': 'not_found'})

    with HTTPServer((args.host, args.port), RuntimeHandler) as server:
        print(f'Listening on http://127.0.0.1:{server.server_port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
