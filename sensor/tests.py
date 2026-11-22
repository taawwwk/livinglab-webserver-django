import datetime

from django.test import TestCase

from .models import IpDb, MobileCheckDb, SensorData

KST = datetime.timezone(datetime.timedelta(hours=9))


def epoch(text):
    return datetime.datetime.strptime(text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=KST).timestamp()


class LatestSensorIpTests(TestCase):
    url = '/sensor/new/ip'

    def data(self, sensor, mac, when, mode='direct'):
        SensorData.objects.create(sensor=sensor, mac=mac, receiver='pi', mode=mode,
                                  temperature=20, co2=400, sensing_time=epoch(when))

    def test_latest_ip_with_mac_and_kst_time(self):
        IpDb.objects.create(sensor='sensor 01', ip='172.30.1.1', time=int(epoch('2026-10-21 09:00:00')))
        IpDb.objects.create(sensor='sensor 01', ip='172.30.1.2', time=int(epoch('2026-10-21 14:20:45')))
        IpDb.objects.create(sensor='sensor 02', ip='172.30.2.1', time=int(epoch('2026-10-01 00:00:05')))
        self.data('sensor 01', 'D8:3A:DD:00:00:01', '2026-10-21 10:00:00')
        self.data('sensor 01', 'D8:3A:DD:00:00:99', '2026-10-21 11:00:00')
        # 더 최근이지만 폰이 보낸 mobile 행의 mac(UUID)은 쓰지 않는다
        self.data('sensor 01', 'FAA379DA-A41A-53CF-C3BC-F1873953ED2B', '2026-10-21 12:00:00', mode='mobile')
        self.data('sensor 02', 'FAA379DA-0000', '2026-10-21 12:00:00', mode='mobile')

        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        rows = {row['sensor']: row for row in r.json()}
        self.assertEqual(rows['sensor 01'], {'sensor': 'sensor 01', 'ip': '172.30.1.2',
                                             'mac': 'D8:3A:DD:00:00:99', 'time': '2026-10-21 14:20:45'})
        # direct 측정 데이터가 없는 센서는 mac null, 자정 직후 시각도 KST 날짜로
        self.assertEqual(rows['sensor 02'], {'sensor': 'sensor 02', 'ip': '172.30.2.1',
                                             'mac': None, 'time': '2026-10-01 00:00:05'})

    def test_empty(self):
        self.assertEqual(self.client.get(self.url).json(), [])


class SensorIpsPageTests(TestCase):
    url = '/sensor/ips/'

    def test_rows_sorted_and_stale_in_red(self):
        import time
        now = int(time.time())
        IpDb.objects.create(sensor='sensor 02', ip='172.30.2.1', time=now - 6 * 3600 - 1)  # 6시간 넘음
        IpDb.objects.create(sensor='sensor 01', ip='172.30.1.1', time=now - 6 * 3600 + 60)  # 6시간 안
        SensorData.objects.create(sensor='sensor 01', mac='D8:3A:DD:00:00:01', receiver='pi', mode='direct',
                                  temperature=20, co2=400, sensing_time=now - 100)

        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertLess(html.index('sensor 01'), html.index('sensor 02'))
        self.assertIn('<div class="row">sensor 01       172.30.1.1       D8:3A:DD:00:00:01  ', html)
        self.assertIn('<div class="row stale">sensor 02       172.30.2.1       -                  ', html)
        self.assertIn('갱신 안 된 센서 1개', html)

    def test_empty(self):
        self.assertContains(self.client.get(self.url), 'IP 기록이 없습니다.')


class MobileSnapshotTests(TestCase):
    def send(self, when, temp, mode='mobile'):
        return self.client.get('/sensor/sensing/', {
            'mac': 'AA', 'sensor': 'sensor 5', 'sender': 'phone-uuid', 'mode': mode,
            'temp': temp, 'co2': 420, 'time': when, 'rssi': -70,
        })

    def test_late_older_upload_is_stored_but_does_not_replace_snapshot(self):
        self.assertEqual(self.send(2000, 21).status_code, 200)
        self.assertEqual(self.send(1000, 18).status_code, 200)  # 서버 중단 뒤 늦게 온 예전 측정
        self.assertEqual(SensorData.objects.filter(sensor='sensor 05', mode='mobile').count(), 2)
        snap = MobileCheckDb.objects.get(sensor='sensor 05')
        self.assertEqual((snap.sensing_time, snap.temperature), (2000, 21))

    def test_newer_upload_replaces_snapshot(self):
        self.send(1000, 18)
        self.send(2000, 21)
        snap = MobileCheckDb.objects.get(sensor='sensor 05')
        self.assertEqual((snap.sensing_time, snap.temperature, snap.rssi), (2000, 21, -70))

    def test_duplicate_snapshot_rows_do_not_break_upload(self):
        for t in (500, 600):
            MobileCheckDb.objects.create(sensor='sensor 05', temperature=1, co2=1, rssi=-1, receiver='x',
                                         sensing_time=t)
        self.assertEqual(self.send(2000, 21).status_code, 200)
        self.assertEqual(set(MobileCheckDb.objects.values_list('sensing_time', flat=True)), {2000})
