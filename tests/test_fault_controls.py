import copy
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import monitor as m
from daily_reset import DailyReset
from notifications import FaultNotifier
from reset_fault import reset


class FaultControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        original = Path.read_text
        self.boot = patch.object(Path, 'read_text', lambda path, *a, **kw: 'test-boot' if str(path) == '/proc/sys/kernel/random/boot_id' else original(path, *a, **kw))
        self.boot.start(); self.addCleanup(self.boot.stop)
        self.clock = patch.object(m, 'boottime_ms', return_value=1000)
        self.clock.start(); self.addCleanup(self.clock.stop)
        self.app = m.App(Path(self.tmp.name)/'cfg', Path(self.tmp.name)/'run')
        self.app.config.update(daily_reset_enabled=True, daily_reset_time='17:55')

    def healthy_fault(self):
        self.app.detector.fault()
        self.app.detector.can_ack = True
        self.app.status.update(updated=time.time(), receiver_ok=True)

    def tick(self, hour=7, minute=55, day=29):
        self.app.daily_reset.tick(datetime(2026,11,day,hour,minute,tzinfo=timezone.utc))

    def test_daily_reset_brisbane_time_once_and_restart(self):
        self.healthy_fault()
        self.tick(minute=54)
        self.assertIsNone(self.app.detector.pending_ack)
        self.tick()
        self.assertIsNotNone(self.app.detector.pending_ack)
        self.app.detector.pending_ack = None
        self.tick()
        self.assertIsNone(self.app.detector.pending_ack)
        self.app.daily_reset = DailyReset(self.app, m.atomic_write)
        self.tick()
        self.assertIsNone(self.app.detector.pending_ack)
        self.tick(day=30)
        self.assertIsNotNone(self.app.detector.pending_ack)

    def test_disabled_time_change_and_no_catchup(self):
        self.healthy_fault()
        self.app.config['daily_reset_enabled'] = False
        self.tick(); self.assertIsNone(self.app.detector.pending_ack)
        self.app.config.update(daily_reset_enabled=True, daily_reset_time='17:40')
        self.tick(); self.assertIsNone(self.app.detector.pending_ack)
        self.assertEqual(self.app.daily_reset.result,'Waiting for scheduled time')
        self.tick(minute=40); self.assertIsNotNone(self.app.detector.pending_ack)

    def test_unsafe_reset_not_deferred(self):
        self.app.detector.fault()
        self.tick()
        self.assertIn('refused',self.app.daily_reset.result)
        self.healthy_fault(); self.tick()
        self.assertIsNone(self.app.detector.pending_ack)

    def test_stale_status_refused_and_no_fault_is_noop(self):
        self.healthy_fault(); self.app.status['updated'] -= 4
        with self.assertRaises(ValueError): self.app.acknowledge()
        self.app.detector.fault_latched=False
        self.assertFalse(self.app.acknowledge())

    def test_ack_rechecked_on_next_feed_and_preserves_manual(self):
        self.healthy_fault(); self.app.config['manual_blackout']=True
        self.app.acknowledge()
        c={**self.app.config, 'latitude':0, 'longitude':0}
        self.assertTrue(self.app.detector.evaluate({'now':100,'aircraft':[dict(hex='nearby',lat=0,lon=0,seen_pos=0)]},c,100,0)[0])
        self.assertTrue(self.app.detector.fault_latched)
        self.assertTrue(self.app.config['manual_blackout'])

    def test_receiver_failure_cancels_pending_ack(self):
        self.healthy_fault(); self.app.acknowledge()
        self.app.poll()  # unconfigured receiver is a receiver failure
        self.assertIsNone(self.app.detector.pending_ack)
        self.assertTrue(self.app.detector.fault_latched)
        self.assertFalse(self.app.detector.can_ack)
        again=m.App(self.app.directory,self.app.runtime)
        self.assertTrue(again.detector.fault_latched)

    def test_config_validation(self):
        for fields in ({'daily_reset_time':'25:00'},{'daily_reset_time':'5:55'}, {'daily_reset_enabled':1},
                       {'notification_enabled':True}, {'notification_kind':'email'},
                       {'notification_url':'http://example.com/hook'},
                       {'notification_url':'https://user:pass@example.com/hook'},
                       {'notification_token':'unsafe\nheader'}):
            with self.subTest(fields=fields), self.assertRaises(ValueError): m.validate(fields)
        self.assertEqual(m.validate({})['daily_reset_time'],'17:55')
        self.assertFalse(m.validate({})['daily_reset_enabled'])

    def enable_notifications(self):
        self.app.config.update(notification_enabled=True,notification_kind='webhook',notification_url='https://example.com/private-hook',notification_token='secret')
        return self.app.notifier

    def event(self, fault=True, receiver=False):
        return dict(fault_latched=fault,receiver_ok=receiver,updated=123)

    def confirm_fault(self, generation=1, receiver=False):
        for now in (300, 330, 360):
            self.app.notifier.observe(self.event(receiver=receiver), self.app.config,
                                      generation, True, now)

    def test_fault_checks_wait_and_reset_on_recovery(self):
        n = self.enable_notifications()
        c = self.app.config
        n.observe(self.event(fault=False), c, 0, False, 0)
        for now in range(45):
            n.observe(self.event(), c, 1, True, 300 + now)
        self.assertTrue(n.pending.empty())
        self.assertIn('2 of 3', n.snapshot()['result'])
        n.observe(self.event(receiver=True), c, 1, False, 345)
        for now in range(46, 106):
            n.observe(self.event(), c, 1, True, 300 + now)
        self.assertTrue(n.pending.empty())
        n.observe(self.event(), c, 1, True, 406)
        n.observe(self.event(), c, 1, True, 436)
        self.assertEqual(n.pending.qsize(), 1)
        self.assertFalse(n.pending.get()[1]['enforcement_enabled'])
        self.confirm_fault(generation=2, receiver=True)
        self.assertEqual(n.pending.get()[1]['reason_code'], 'position_fault')

    def test_poll_blacks_out_immediately_and_delays_alert(self):
        n = self.enable_notifications()
        self.app.config.update(enforce=True, daily_reset_enabled=False)
        for now in (0, 1, 29, 30, 59):
            with patch.object(m, 'boottime_ms', return_value=(300 + now) * 1000):
                self.app.poll()
            self.assertTrue(self.app.status['blocked'])
            self.assertTrue(self.app.status['fault_latched'])
            self.assertTrue(n.pending.empty())
        with patch.object(m, 'boottime_ms', return_value=360_000):
            self.app.poll()
        self.assertEqual(n.pending.qsize(), 1)

    def test_startup_grace_from_device_boot(self):
        n = self.enable_notifications()
        for uptime in (10, 40, 70, 299.999):
            n.observe(self.event(), self.app.config, 1, True, uptime)
            self.assertTrue(n.pending.empty())
        self.assertIn('startup grace period', n.snapshot()['result'])
        n.observe(self.event(), self.app.config, 1, True, 300)
        self.assertEqual(n.pending.qsize(), 1)

    def test_startup_acknowledgement_runs_once_per_boot(self):
        self.healthy_fault()
        self.assertFalse(self.app.acknowledge_startup_fault(299.999))
        self.assertIsNone(self.app.detector.pending_ack)
        self.assertTrue(self.app.acknowledge_startup_fault(300))
        self.assertIsNotNone(self.app.detector.pending_ack)
        restarted = m.App(self.app.directory, self.app.runtime)
        self.assertTrue(restarted.startup_reset_done)
        self.assertFalse(restarted.acknowledge_startup_fault(301))

    def test_fault_cleared_during_startup_grace_does_not_alert(self):
        n = self.enable_notifications()
        for uptime in (10, 40, 70):
            n.observe(self.event(), self.app.config, 1, True, uptime)
        n.observe(self.event(receiver=True), self.app.config, 1, False, 100)
        n.observe(self.event(receiver=True), self.app.config, 1, False, 300)
        self.assertTrue(n.pending.empty())

    def test_notification_auth_projection_and_failed_delivery_isolated(self):
        n=self.enable_notifications(); self.confirm_fault()
        c,event=n.pending.get()
        class Response:
            status=202
            def __enter__(self):return self
            def __exit__(self,*args):pass
        with patch.object(n.opener,'open',return_value=Response()) as send:
            self.assertTrue(n.deliver(c,event))
        req=send.call_args[0][0]
        self.assertEqual(req.get_header('Authorization'),'Bearer secret')
        self.assertEqual(json.loads(req.data)['event'],'aircraft_blackout_fault')
        self.assertNotIn('private-hook',req.data.decode())
        self.assertNotIn('receiver_url',req.data.decode())
        with patch.object(n.opener,'open',side_effect=OSError('secret URL must not leak')):
            self.assertFalse(n.deliver(c,event))
        self.assertNotIn('secret',n.snapshot()['result'])
        self.assertEqual(self.app.status['reason'],'Starting')
        self.app.config['notification_enabled']=False
        with patch.object(n.opener,'open') as send:
            n.deliver(c,event);send.assert_not_called()

    def test_ntfy_text_payload_and_nonblocking_queue(self):
        n=self.enable_notifications();self.app.config['notification_kind']='ntfy'
        self.confirm_fault();c,event=n.pending.get()
        with patch.object(n.opener,'open',side_effect=OSError()) as send:
            n.deliver(c,event)
        req=send.call_args[0][0]
        self.assertEqual(req.get_header('Priority'),'high')
        self.assertIn(b'Blackout requested',req.data)
        # A stalled delivery worker cannot block receiver polls, even during a burst.
        for generation in range(50): self.confirm_fault(generation)
        self.assertEqual(n.pending.qsize(),16)

    def test_reset_helper_posts_to_fixed_authenticated_local_endpoint(self):
        class Response(io.BytesIO):
            status=200
        with patch('reset_fault.build_opener') as opener:
            opener.return_value.open.return_value=Response(b'{"ok":true}')
            self.assertEqual(reset(str(self.app.directory),32380),0)
        req=opener.return_value.open.call_args[0][0]
        self.assertEqual(req.full_url,'http://127.0.0.1:32380/api/acknowledge')
        self.assertEqual(req.method,'POST')
        self.assertEqual(req.get_header('X-blackout-ui'),'1')
        self.assertTrue(req.get_header('Authorization').startswith('Basic '))


if __name__=='__main__':unittest.main()
