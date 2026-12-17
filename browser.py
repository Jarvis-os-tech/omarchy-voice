"""One short-lived Chromium session; never attach to the operator's browser."""
import http.client
import json
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit


def browse(port, url, params):
    def call(path, data=None):
        client = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        try:
            client.request('GET' if data is None else 'POST', path,
                           None if data is None else json.dumps(data), {'Content-Type': 'application/json'})
            reply = client.getresponse()
            if reply.status != 200:
                raise ValueError('webdriver_request_failed')
            return json.loads(reply.read(262144))['value']
        finally:
            client.close()

    options = {'binary': '/usr/bin/chromium', 'args': ['--headless', '--mute-audio', '--disable-background-networking', '--window-size=1280,800']}
    session = call('/session', {'capabilities': {'alwaysMatch': {'goog:chromeOptions': options}}})
    base = '/session/' + session['sessionId']
    try:
        call(base + '/url', {'url': url})
        observed = call(base + '/url')
        if urlsplit(observed).netloc != urlsplit(url).netloc or not observed.startswith('https://'):
            raise ValueError('unexpected_origin')
        if params:
            if observed != url or params['destination'] == observed:
                raise ValueError('unexpected_start_page')
            if 'selector' in params:
                matches = call(base + '/elements', {'using': 'css selector', 'value': params['selector']})
                if len(matches) != 1:
                    raise ValueError('ambiguous_element')
                element = matches[0]['element-6066-11e4-a52e-4f735466cecf']
                call(base + '/element/' + element + '/click', {})
            else:
                pointer = [{'type': 'pointerMove', 'duration': 0, 'x': params['x'], 'y': params['y']},
                           {'type': 'pointerDown', 'button': 0}, {'type': 'pointerUp', 'button': 0}]
                call(base + '/actions', {'actions': [{'type': 'pointer', 'id': 'mouse', 'actions': pointer}]})
            for _ in range(40):
                observed = call(base + '/url')
                if observed == params['destination']:
                    break
                time.sleep(0.05)
            else:
                raise ValueError('navigation_unconfirmed')
        return {'url': observed, 'title': call(base + '/title')}
    finally:
        client = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            client.request('DELETE', base)
            client.getresponse().read()
        finally:
            client.close()


if __name__ == '__main__':
    with subprocess.Popen(['/usr/bin/chromedriver', '--port=0'], stdout=subprocess.PIPE, text=True) as driver:
        try:
            for line in driver.stdout:
                match = re.search(r'started successfully on port (\d+)', line)
                if match:
                    print(json.dumps(browse(int(match[1]), sys.argv[1], json.loads(sys.argv[2]))))
                    break
            else:
                sys.exit(1)
        finally:
            driver.terminate()
