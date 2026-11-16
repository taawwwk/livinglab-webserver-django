import datetime
import fcntl
import os
import tempfile
from unittest import mock

from django.core.cache import caches
from django.db import OperationalError, connection
from django.test import TestCase, override_settings

from . import history, query_guard
from .models import SensorData, SensorLocation

KST = datetime.timezone(datetime.timedelta(hours=9))
KEYS = {'Team 1': 'key-one', 'Team 2': 'key-two', 'Team 3': 'opensrc-team 3'}


def epoch(text):
    return datetime.datetime.strptime(text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=KST).timestamp()


class HistoryTestBase(TestCase):
    url = '/sensor/api/history'

    def setUp(self):
        self.slot_dir = tempfile.mkdtemp()
        patcher = override_settings(SENSOR_API_KEYS=KEYS, SENSOR_HISTORY_RATE='1000/min',
                                    HEAVY_QUERY_SLOT_DIR=self.slot_dir)
        patcher.enable()
        self.addCleanup(patcher.disable)
        caches['api_throttle'].clear()
        SensorLocation.objects.create(sensor='sensor 01', latitude=36.6, longitude=127.4)
        SensorLocation.objects.create(sensor='sensor 02', latitude=36.6, longitude=127.4)

    def row(self, when, sensor='sensor 01', mode='direct', temp=20.0):
        return SensorData.objects.create(sensor=sensor, mac='D8:3A:DD:00:00:01', receiver='pi', mode=mode,
                                         temperature=temp, co2=420, sensing_time=epoch(when))

    def get(self, key='key-one', **params):
        headers = {'HTTP_X_API_KEY': key} if key else {}
        return self.client.get(self.url, params, **headers)


class HistoryAuthTests(HistoryTestBase):
    def test_missing_key_is_401(self):
        r = self.get(key=None, sensor='sensor 01', start='2026-11-01')
        self.assertEqual(r.status_code, 401)

    def test_wrong_key_is_401(self):
        r = self.get(key='nope', sensor='sensor 01', start='2026-11-01')
        self.assertEqual(r.status_code, 401)

    def test_key_ignores_spaces_and_case(self):
        for key in ('opensrc-team 3', 'OPENSRC-TEAM3', ' opensrc-team  3 '):
            self.assertEqual(self.get(key=key, sensor='sensor 01', start='2026-11-01').status_code, 200, key)
        self.assertEqual(self.get(key='opensrc-team 4', sensor='sensor 01', start='2026-11-01').status_code, 401)

    @override_settings(SENSOR_API_KEYS={})
    def test_no_keys_configured_rejects_everyone(self):
        r = self.get(sensor='sensor 01', start='2026-11-01')
        self.assertEqual(r.status_code, 401)

    def test_rate_limit_is_per_key(self):
        with override_settings(SENSOR_HISTORY_RATE='2/min'):
            for _ in range(2):
                self.assertEqual(self.get(sensor='sensor 01', start='2026-11-01').status_code, 200)
            r = self.get(sensor='sensor 01', start='2026-11-01')
            self.assertEqual(r.status_code, 429)
            self.assertIn('Retry-After', r)
            # 다른 팀 키는 영향받지 않는다
            self.assertEqual(self.get(key='key-two', sensor='sensor 01', start='2026-11-01').status_code, 200)


class HistoryParamTests(HistoryTestBase):
    def assert_400(self, fragment, **params):
        r = self.get(**params)
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn(fragment, r.json()['error'])

    def test_sensor_required_and_single(self):
        self.assert_400('sensor를 1개', start='2026-11-01')
        self.assert_400('sensor를 1개', sensor='sensor 01,sensor 02', start='2026-11-01')

    def test_unknown_sensor(self):
        self.assert_400('등록되지 않은 센서', sensor='sensor 99', start='2026-11-01')

    def test_sensor_name_is_normalized(self):
        self.row('2026-11-01 10:00:00')
        r = self.get(sensor='sensor1', start='2026-11-01', end='2026-11-02')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['sensor'], 'sensor 01')
        self.assertEqual(r.json()['count'], 1)

    def test_mode_must_be_known(self):
        self.assert_400('mode', sensor='sensor 01', start='2026-11-01', mode='phone')

    def test_start_required_and_parsed_strictly(self):
        self.assert_400('start를 지정', sensor='sensor 01')
        self.assert_400('start 형식', sensor='sensor 01', start='yesterday')

    def test_range_is_capped_at_seven_days(self):
        self.assert_400('최대 7일', sensor='sensor 01', start='2026-11-01', end='2026-11-08T00:00:01')
        self.assertEqual(self.get(sensor='sensor 01', start='2026-11-01', end='2026-11-08').status_code, 200)

    def test_end_after_start(self):
        self.assert_400('end는 start보다', sensor='sensor 01', start='2026-11-02', end='2026-11-01')

    def test_limit_bounds(self):
        self.assert_400('limit은 1 ~ 5000', sensor='sensor 01', start='2026-11-01', limit='5001')
        self.assert_400('limit은 1 ~ 5000', sensor='sensor 01', start='2026-11-01', limit='0')
        self.assert_400('limit은 정수', sensor='sensor 01', start='2026-11-01', limit='many')

    def test_bad_cursor(self):
        self.assert_400('cursor가 올바르지', sensor='sensor 01', start='2026-11-01', cursor='%%%')
        outside = history.encode_cursor(epoch('2026-10-01 00:00:00'), 1)
        self.assert_400('범위 밖', sensor='sensor 01', start='2026-11-01', end='2026-11-02', cursor=outside)


class HistoryDataTests(HistoryTestBase):
    def test_rows_in_range_for_one_sensor(self):
        self.row('2026-10-31 23:59:59')                      # start 전
        a = self.row('2026-11-01 00:00:00')                  # start 포함
        self.row('2026-11-01 12:00:00', sensor='sensor 02')  # 다른 센서
        b = self.row('2026-11-01 23:59:59', mode='mobile')
        self.row('2026-11-02 00:00:00')                      # end 제외

        r = self.get(sensor='sensor 01', start='2026-11-01', end='2026-11-02')
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['count'], 2)
        self.assertIsNone(body['next_cursor'])
        self.assertEqual([x['timestamp'] for x in body['rows']], [a.sensing_time, b.sensing_time])
        self.assertEqual(body['rows'][0], {
            'time': '2026-11-01T00:00:00+09:00', 'timestamp': a.sensing_time, 'sensor': 'sensor 01',
            'mode': 'direct', 'temp': 20.0, 'co2': 420, 'rssi': None, 'mac': 'D8:3A:DD:00:00:01', 'sender': 'pi',
        })

    def test_mode_filter(self):
        self.row('2026-11-01 10:00:00')
        self.row('2026-11-01 10:00:10', mode='mobile')
        r = self.get(sensor='sensor 01', start='2026-11-01', end='2026-11-02', mode='mobile')
        self.assertEqual([x['mode'] for x in r.json()['rows']], ['mobile'])

    def test_cursor_pages_through_everything_once_even_with_equal_timestamps(self):
        # 같은 시각 행이 페이지 경계에 걸쳐도 빠지거나 겹치지 않아야 한다
        ids = [self.row('2026-11-01 10:00:00', temp=t).id for t in range(3)]
        ids += [self.row('2026-11-01 10:00:10', temp=t).id for t in range(2)]
        seen, params, pages = [], {'sensor': 'sensor 01', 'start': '2026-11-01', 'end': '2026-11-02', 'limit': 2}, 0
        while True:
            body = self.get(**params).json()
            pages += 1
            seen += [(x['timestamp'], x['temp']) for x in body['rows']]
            if not body['next_cursor']:
                break
            params['cursor'] = body['next_cursor']
            self.assertTrue(body['next'].startswith('/sensor/api/history?'))
        self.assertEqual(pages, 3)
        expected = [(r.sensing_time, r.temperature) for r in SensorData.objects.filter(id__in=ids).order_by('sensing_time', 'id')]
        self.assertEqual(seen, expected)

    def test_next_url_works_as_is(self):
        for s in range(3):
            self.row(f'2026-11-01 10:00:0{s}')
        first = self.get(sensor='sensor 01', start='2026-11-01', end='2026-11-02', limit=2).json()
        r = self.client.get(first['next'], HTTP_X_API_KEY='key-one')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['count'], 1)
        self.assertIsNone(r.json()['next'])

    def test_default_end_is_seven_days_or_now(self):
        r = self.get(sensor='sensor 01', start='2026-11-01')
        body = r.json()
        self.assertEqual(body['end'] - body['start'], 7 * 86400)


class HistoryProtectionTests(HistoryTestBase):
    def test_busy_when_all_slots_are_taken(self):
        held = []
        for i in range(2):
            fd = os.open(os.path.join(self.slot_dir, f'slot{i}.lock'), os.O_RDWR | os.O_CREAT)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(fd)
        try:
            r = self.get(sensor='sensor 01', start='2026-11-01')
            self.assertEqual(r.status_code, 503)
            self.assertEqual(r['Retry-After'], '2')
        finally:
            for fd in held:
                os.close(fd)
        self.assertEqual(self.get(sensor='sensor 01', start='2026-11-01').status_code, 200)

    def test_slot_is_released_after_request(self):
        for _ in range(3):  # 자리 2개보다 많이 연달아 요청해도 계속 성공
            self.assertEqual(self.get(sensor='sensor 01', start='2026-11-01').status_code, 200)

    def test_statement_timeout_cancels_slow_query_and_resets(self):
        with self.assertRaises(OperationalError) as ctx:
            with query_guard.statement_timeout(50):
                with connection.cursor() as cur:
                    cur.execute('SELECT pg_sleep(1)')
        self.assertEqual(ctx.exception.__cause__.pgcode, query_guard.QUERY_CANCELED)
        # 정상 종료한 뒤에는 상한이 남지 않는다
        with query_guard.statement_timeout(50):
            pass
        with connection.cursor() as cur:
            cur.execute('SHOW statement_timeout')
            self.assertEqual(cur.fetchone()[0], '0')

    def test_timeout_becomes_503(self):
        try:
            with query_guard.statement_timeout(50):
                with connection.cursor() as cur:
                    cur.execute('SELECT pg_sleep(1)')
        except OperationalError as e:
            canceled = e
        with mock.patch.object(history, 'fetch_rows', side_effect=canceled):
            r = self.get(sensor='sensor 01', start='2026-11-01')
        self.assertEqual(r.status_code, 503)
        self.assertIn('시간이 초과', r.json()['error'])
