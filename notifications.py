"""Opt-in fault alerts. Delivery never runs in the receiver/output renewal loop."""
import copy
import json
import queue
import threading
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

FAULT_RETRY_SECONDS = 30
FAULT_FAILURE_LIMIT = 3
DEVICE_START_GRACE_SECONDS = 300

NOTIFICATION_DEFAULTS = dict(notification_enabled=False, notification_kind='ntfy',
                             notification_url='', notification_token='')


def validate_notifications(c):
    if type(c['notification_enabled']) is not bool:
        raise ValueError('notification_enabled must be true or false')
    if c['notification_kind'] not in ('ntfy', 'webhook'):
        raise ValueError('Choose ntfy or webhook notifications')
    for name in ('notification_url', 'notification_token'):
        if not isinstance(c[name], str) or len(c[name]) > 4096 or any(ord(ch) < 32 or ord(ch) == 127 for ch in c[name]):
            raise ValueError('Notification URL and token must be text without control characters')
    if c['notification_url']:
        try:
            u = urlsplit(c['notification_url'])
            valid = u.scheme == 'https' and u.hostname and not u.username and not u.password and not u.fragment and u.port in (None, 443)
        except ValueError:
            valid = False
        if not valid:
            raise ValueError('Use an HTTPS notification URL on port 443 without username, password or fragment')
    if c['notification_enabled'] and not c['notification_url']:
        raise ValueError('Set a notification URL before enabling fault alerts')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Notification redirects are not allowed')


class FaultNotifier:
    def __init__(self, app):
        self.app = app
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.pending = queue.Queue(maxsize=16)
        self.seen = None
        self.fault_identity = None
        self.failure_count = 0
        self.next_fault_check = 0
        self.status = dict(result='Disabled', last_success=None)
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.status)

    def observe(self, status, config, generation, fault_active, uptime):
        # Receiver polling and blackout enforcement run at their normal cadence.
        enabled = config['notification_enabled']
        identity = (generation, config['notification_url'], config['notification_kind'],
                    config['notification_token'])
        if not enabled or not status['fault_latched'] or not fault_active:
            self.fault_identity = None
            if not enabled:
                self.seen = None
            with self.lock:
                if not enabled:
                    self.status['result'] = 'Disabled'
                elif self.seen != identity:
                    self.status['result'] = 'Ready'
            return
        if self.seen == identity:
            return
        if self.fault_identity != identity:
            self.fault_identity = identity
            self.failure_count = 0
            self.next_fault_check = uptime
        if self.failure_count < FAULT_FAILURE_LIMIT:
            if uptime < self.next_fault_check:
                return
            self.failure_count += 1
            self.next_fault_check = uptime + FAULT_RETRY_SECONDS
        if self.failure_count < FAULT_FAILURE_LIMIT:
            with self.lock:
                self.status['result'] = (
                    f'Fault check {self.failure_count} of {FAULT_FAILURE_LIMIT} failed; '
                    f'rechecking in {FAULT_RETRY_SECONDS} seconds'
                )
            return
        if uptime < DEVICE_START_GRACE_SECONDS:
            with self.lock:
                self.status['result'] = 'Fault confirmed; waiting for the 300-second device startup grace period'
            return
        self.seen = identity
        # Deliberately omit receiver URLs/errors, credentials and coordinates.
        code = 'position_fault' if status['receiver_ok'] else 'receiver_fault'
        message = ('Aircraft tracking fault requires acknowledgement.' if status['receiver_ok']
                   else 'Aircraft receiver feed failed validation or is unavailable.')
        event = dict(event='aircraft_blackout_fault', title='Aircraft Blackout fault',
                     message=message + ' Blackout requested. Check the Aircraft Blackout panel in FPP.',
                     reason_code=code, occurred_at=status['updated'],
                     enforcement_enabled=config['enforce'], fault_generation=generation)
        item = (copy.deepcopy(config), event)
        try:
            self.pending.put_nowait(item)
        except queue.Full:
            self.pending.get_nowait()
            self.pending.put_nowait(item)
        with self.lock:
            self.status['result'] = 'Queued'

    def deliver(self, config, event):
        # Skip queued alerts if their destination/settings have since changed.
        with self.app.lock:
            if any(self.app.config[k] != config[k] for k in NOTIFICATION_DEFAULTS):
                return
        headers = {'User-Agent': 'FPP-AircraftBlackout/1.0'}
        if config['notification_token']:
            headers['Authorization'] = 'Bearer ' + config['notification_token']
        if config['notification_kind'] == 'ntfy':
            headers.update({'Content-Type': 'text/plain; charset=utf-8', 'Title': event['title'],
                            'Priority': 'high', 'Tags': 'warning'})
            body = event['message'].encode()
        else:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(event, allow_nan=False).encode()
        req = Request(config['notification_url'], data=body, headers=headers, method='POST')
        try:
            with self.opener.open(req, timeout=5) as response:
                if not 200 <= response.status < 300:
                    raise ValueError('Notification rejected')
            with self.lock:
                self.status = dict(result='Accepted by notification service', last_success=time.time())
            return True
        except Exception:
            with self.lock:
                self.status['result'] = 'Delivery failed; check notification settings and network'
            return False

    def start(self):
        def run():
            while not self.stop.is_set():
                try:
                    config, event = self.pending.get(timeout=.5)
                except queue.Empty:
                    continue
                for attempt in range(3):
                    result = self.deliver(config, event)
                    if result is not False or attempt == 2 or self.stop.wait(30):
                        break
        self.thread = threading.Thread(target=run, daemon=True, name='aircraft-fault-notifications')
        self.thread.start()
