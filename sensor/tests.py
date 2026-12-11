import datetime

from django.db import IntegrityError, transaction
from django.test import TestCase

from .models import IpDb, MobileCheckDb, SensorCheckDb, SensorData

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

    def test_one_snapshot_row_per_sensor(self):
        MobileCheckDb.objects.create(sensor='sensor 05', temperature=1, co2=1, rssi=-1, receiver='x', sensing_time=500)
        with self.assertRaises(IntegrityError), transaction.atomic():
            MobileCheckDb.objects.create(sensor='sensor 05', temperature=1, co2=1, rssi=-1, receiver='x',
                                         sensing_time=600)
        self.assertEqual(self.send(2000, 21).status_code, 200)
        self.assertEqual(list(MobileCheckDb.objects.values_list('sensing_time', flat=True)), [2000])

    def test_snapshot_keeps_decimal_temperature(self):
        self.send(2000, 15.789)
        self.assertEqual(MobileCheckDb.objects.get(sensor='sensor 05').temperature, 15.79)
        self.send(3000, 16.744, mode='direct')
        self.assertEqual(SensorCheckDb.objects.get(sensor='sensor 05').temperature, 16.74)
        r = self.client.get('/sensor/api/realtime')
        self.assertEqual(r.status_code, 200)

    def test_snapshot_insert_race_updates_existing_row(self):
        # 다른 요청이 exists() 확인과 create 사이에 행을 만든 상황: create가 IntegrityError를 내도
        # 요청은 성공하고, 더 새 측정이면 그 행을 덮어쓴다
        from unittest import mock

        def exists_then_someone_inserts():
            MobileCheckDb.objects.create(sensor='sensor 05', temperature=1, co2=1, rssi=-1, receiver='other',
                                         sensing_time=1000)
            return False

        with mock.patch('django.db.models.query.QuerySet.exists', side_effect=exists_then_someone_inserts):
            self.assertEqual(self.send(2000, 21).status_code, 200)
        snap = MobileCheckDb.objects.get(sensor='sensor 05')
        self.assertEqual((snap.sensing_time, snap.temperature), (2000, 21))


class SensorMapEmptyTests(TestCase):
    def setUp(self):
        from .models import SensorLocation
        SensorLocation.objects.create(sensor='sensor 01', latitude=36.62, longitude=127.45)
        SensorLocation.objects.create(sensor='sensor 11', latitude=36.63, longitude=127.46)
        SensorCheckDb.objects.create(sensor='sensor 01', temperature=15.79, co2=900, sensing_time=epoch('2026-12-11 16:00:00'))
        # sensor 11: 스냅샷은 없고 예전 원시 데이터와 IP 기록만 있다
        SensorData.objects.create(sensor='sensor 11', mac='D8', receiver='pi', mode='direct', temperature=30, co2=500,
                                  sensing_time=epoch('2025-07-02 17:07:00'))
        IpDb.objects.create(sensor='sensor 11', ip='172.30.1.11', time=int(epoch('2026-11-07 20:43:00')))

    def test_default_response_is_unchanged(self):
        r = self.client.get('/sensor/api/map')
        self.assertEqual([e['sensor'] for e in r.json()], ['sensor 01'])

    def test_include_empty_adds_located_sensors_without_data(self):
        r = self.client.get('/sensor/api/map', {'include_empty': '1'})
        by = {e['sensor']: e for e in r.json()}
        self.assertEqual(set(by), {'sensor 01', 'sensor 11'})
        e = by['sensor 11']
        self.assertEqual((e['mode'], e['fresh'], e['temperature'], e['co2'], e['time']), ('none', False, None, None, None))
        self.assertEqual((e['last_data'], e['last_ip']), ('2025-07-02 17:07', '2026-11-07 20:43'))
        self.assertEqual(by['sensor 01']['temperature'], 15.79)
