"""Once-daily acknowledgement using Brisbane civil time, without cron or FPPD edits."""
from datetime import datetime
import re
from zoneinfo import ZoneInfo

DAILY_DEFAULTS = dict(daily_reset_enabled=False, daily_reset_time='17:55')


def validate_daily_reset(c):
    if type(c['daily_reset_enabled']) is not bool:
        raise ValueError('daily_reset_enabled must be true or false')
    if not isinstance(c['daily_reset_time'], str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', c['daily_reset_time']):
        raise ValueError('Daily reset time must be HH:MM in Brisbane time')


class DailyReset:
    def __init__(self, app, write):
        self.app = app
        self.write = write
        self.path = app.directory / 'aircraft-blackout.daily-reset'
        try:
            self.last_day = self.path.read_text().strip()
        except FileNotFoundError:
            self.last_day = ''
        self.result = 'Waiting for scheduled time'

    def tick(self, now=None):
        # Runs after a completed receiver poll, under App.lock.
        c = self.app.config
        if not c['daily_reset_enabled']:
            self.result = 'Disabled'
            return
        if self.result == 'Disabled':
            self.result = 'Waiting for scheduled time'
        now = datetime.now(ZoneInfo('Australia/Brisbane')) if now is None else now.astimezone(ZoneInfo('Australia/Brisbane'))
        day = now.date().isoformat()
        if now.strftime('%H:%M') != c['daily_reset_time'] or self.last_day == day:
            return
        # Persist before acting: restart/clock rollback must not repeat a reset.
        try:
            self.write(self.path, day+'\n', 0o600)
        except OSError:
            self.result = 'Reset skipped: unable to save daily reset record'
            return
        self.last_day = day
        try:
            requested = self.app.acknowledge()
            self.result = f'{day} {c["daily_reset_time"]}: ' + ('acknowledgement requested' if requested else 'no latched fault')
        except ValueError:
            self.result = f'{day} {c["daily_reset_time"]}: reset refused; receiver or aircraft checks did not permit acknowledgement'

    def snapshot(self):
        return dict(result=self.result, last_attempt_date=self.last_day or None, timezone='Australia/Brisbane')
