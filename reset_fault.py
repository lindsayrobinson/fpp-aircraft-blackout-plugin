#!/usr/bin/env python3
"""FPP Run Script helper: authenticated acknowledgement, never a forced clear."""
import argparse
import base64
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Redirect refused')


def reset(config_dir='/home/fpp/media/config', port=32380):
    try:
        key = (Path(config_dir) / 'aircraft-blackout.key').read_text().strip()
        auth = base64.b64encode(('admin:' + key).encode()).decode()
        req = Request(f'http://127.0.0.1:{port}/api/acknowledge', data=b'{}', method='POST',
                      headers={'Authorization': 'Basic ' + auth, 'X-Blackout-UI': '1',
                               'Content-Type': 'application/json'})
        with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=3) as response:
            if response.status != 200 or json.load(response).get('ok') is not True:
                raise ValueError('Reset rejected')
        print('Fault reset requested (or no fault latched). Receiver checks and clear delay still apply.')
        return 0
    except HTTPError as exc:
        print('Fault reset refused; check receiver health and blocking aircraft in FPP.', file=sys.stderr)
        return 1
    except Exception:
        print('Fault reset unavailable; check Aircraft Blackout monitor and local credentials.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--config-dir', default='/home/fpp/media/config')
    parser.add_argument('--port', type=int, default=32380)
    args = parser.parse_args()
    sys.exit(reset(args.config_dir, args.port))
