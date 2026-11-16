"""센서 원시 데이터 조회 API (GET /sensor/api/history) — 텀 프로젝트 팀 제공용.

sensor_sensor_data는 1,200만 행이 넘고, 같은 gunicorn worker 4개가 센서 수신(GET /sensor/sensing/)도
처리한다. 조회가 worker를 오래 붙잡으면 센서 데이터가 그대로 유실되므로, 요청 하나가 쓸 수 있는
자원을 아래처럼 막는다.

1. 범위 강제: 센서 1대, 기간 최대 SENSOR_HISTORY_MAX_DAYS일, 한 번에 최대 SENSOR_HISTORY_MAX_LIMIT행.
   더 받으려면 응답의 next_cursor로 이어서 요청한다 (keyset 페이지 — OFFSET을 쓰지 않아 몇 번째
   페이지든 비용이 같다).
2. 팀별 API 키 + 키당 호출 횟수 제한 (SENSOR_HISTORY_RATE). 키는 .env의 SENSOR_API_KEYS에만 둔다.
3. 동시 실행 상한과 DB 쿼리 시간 상한 (sensor/query_guard.py): 6주차 source=lab API와 자리를 함께 쓴다.
   자리가 없거나 시간을 넘기면 바로 503을 돌려준다.
"""
import base64
import binascii
import hmac
import logging
import time
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import caches
from django.db import OperationalError
from django.db.models import Q
from rest_framework import authentication, exceptions
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from .models import SensorData, SensorLocation
from .query_guard import is_query_canceled, query_slot, statement_timeout

logger = logging.getLogger(__name__)

API_KEY_HEADER = 'X-API-Key'
MODES = ('direct', 'mobile')
FIELDS = ('id', 'sensor', 'mode', 'temperature', 'co2', 'sensing_time', 'rssi', 'mac', 'receiver')
KST = ZoneInfo(settings.TIME_ZONE)


# ---------------------------------------------------------------------------
# 인증 / 호출 횟수 제한
# ---------------------------------------------------------------------------
class APIKeyClient:
    is_authenticated = True
    is_anonymous = False

    def __init__(self, name):
        self.key_id = name

    def __str__(self):
        return f'history-key:{self.key_id}'


def _normalize_key(value):
    # 실습 때 쓰던 팀 key('opensrc-team 1')를 그대로 쓰므로, 6주차 API처럼 공백·대소문자 차이는 봐준다
    return ''.join(value.split()).lower().encode()


def match_api_key(given):
    """SENSOR_API_KEYS({이름: 키}) 중 일치하는 키의 이름. 타이밍 차이가 나지 않도록 전부 비교한다."""
    matched = None
    given_bytes = _normalize_key(given)
    for name, key in settings.SENSOR_API_KEYS.items():
        if hmac.compare_digest(given_bytes, _normalize_key(key)):
            matched = name
    return matched


class HistoryAPIKeyAuthentication(authentication.BaseAuthentication):
    def authenticate(self, request):
        given = request.headers.get(API_KEY_HEADER)
        if not given:
            return None  # → 401
        name = match_api_key(given)
        if name is None:
            raise exceptions.AuthenticationFailed('API 키가 올바르지 않습니다.')
        return APIKeyClient(name), None

    def authenticate_header(self, request):
        return API_KEY_HEADER  # 있어야 DRF가 403이 아닌 401로 응답한다


class HistoryKeyRateThrottle(SimpleRateThrottle):
    """키당 호출 횟수. 기본 LocMemCache는 worker마다 따로 세므로 worker들이 공유하는 파일 캐시를 쓴다."""
    scope = 'sensor_history'

    def __init__(self):
        self.cache = caches[settings.API_THROTTLE_CACHE]
        super().__init__()

    def get_rate(self):
        return settings.SENSOR_HISTORY_RATE

    def get_cache_key(self, request, view):
        key_id = getattr(request.user, 'key_id', None)
        if key_id is None:
            return None
        # 팀 이름의 공백은 캐시 키에 쓸 수 없어 바꾼다
        return self.cache_format % {'scope': self.scope, 'ident': key_id.replace(' ', '_')}


# ---------------------------------------------------------------------------
# 파라미터
# ---------------------------------------------------------------------------
class BadRequest(Exception):
    pass


def parse_time(name, value):
    """unix timestamp 또는 ISO 날짜/시각(시간대 없으면 KST). 틀린 값을 조용히 기본값으로 바꾸지 않는다."""
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise BadRequest(f'{name} 형식이 올바르지 않습니다: "{value}" '
                         '(unix timestamp 또는 2026-11-01, 2026-11-01T13:00 형식)')
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.timestamp()


def encode_cursor(sensing_time, row_id):
    raw = f'{sensing_time!r},{row_id}'.encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def decode_cursor(value):
    try:
        raw = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4)).decode()
        ts, row_id = raw.split(',')
        return float(ts), int(row_id)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise BadRequest('cursor가 올바르지 않습니다. 직전 응답의 next_cursor를 그대로 넣으세요.')


def parse_params(params):
    from .views import normalize_sensor_name  # views가 무거워 순환 import를 피한다

    raw_sensor = (params.get('sensor') or '').strip()
    if not raw_sensor or ',' in raw_sensor:
        raise BadRequest('sensor를 1개 지정하세요 (예: sensor=sensor 01). 여러 센서는 센서마다 따로 요청합니다.')
    sensor = normalize_sensor_name(raw_sensor)
    known = set(SensorLocation.objects.values_list('sensor', flat=True))
    if sensor not in known:
        raise BadRequest(f'등록되지 않은 센서입니다: "{raw_sensor}". 센서 목록은 /sensor/api/map 에서 확인하세요.')

    mode = (params.get('mode') or '').strip().lower() or None
    if mode is not None and mode not in MODES:
        raise BadRequest('mode는 생략하거나 direct 또는 mobile이어야 합니다.')

    if not params.get('start'):
        raise BadRequest('start를 지정하세요 (예: start=2026-11-01).')
    start = parse_time('start', params['start'])
    max_span = settings.SENSOR_HISTORY_MAX_DAYS * 86400
    if params.get('end'):
        end = parse_time('end', params['end'])
    else:
        end = min(start + max_span, time.time())
    if end <= start:
        raise BadRequest('end는 start보다 뒤여야 합니다.')
    if end - start > max_span:
        raise BadRequest(f'기간은 최대 {settings.SENSOR_HISTORY_MAX_DAYS}일입니다. 기간을 나눠서 요청하세요.')

    try:
        limit = int(params.get('limit') or settings.SENSOR_HISTORY_DEFAULT_LIMIT)
    except ValueError:
        raise BadRequest('limit은 정수여야 합니다.')
    if not 1 <= limit <= settings.SENSOR_HISTORY_MAX_LIMIT:
        raise BadRequest(f'limit은 1 ~ {settings.SENSOR_HISTORY_MAX_LIMIT} 사이여야 합니다.')

    cursor = decode_cursor(params['cursor']) if params.get('cursor') else None
    if cursor is not None and not start <= cursor[0] < end:
        raise BadRequest('cursor가 start~end 범위 밖입니다. 같은 start/end로 이어서 요청하세요.')

    return {'sensor': sensor, 'mode': mode, 'start': start, 'end': end, 'limit': limit, 'cursor': cursor}


# ---------------------------------------------------------------------------
# 조회
# ---------------------------------------------------------------------------
def fetch_rows(p):
    qs = SensorData.objects.filter(sensor=p['sensor'], sensing_time__gte=p['start'], sensing_time__lt=p['end'])
    if p['mode']:
        qs = qs.filter(mode=p['mode'])
    if p['cursor']:
        ts, row_id = p['cursor']
        qs = qs.filter(Q(sensing_time__gt=ts) | Q(sensing_time=ts, id__gt=row_id))
    # 다음 페이지가 있는지 알려고 1행 더 읽는다
    qs = qs.order_by('sensing_time', 'id').values_list(*FIELDS)[:p['limit'] + 1]

    with statement_timeout():
        return list(qs)



def serialize(row):
    row_id, sensor, mode, temp, co2, sensing_time, rssi, mac, receiver = row
    return {
        'time': datetime.fromtimestamp(sensing_time, tz=KST).isoformat(timespec='seconds'),
        'timestamp': sensing_time,
        'sensor': sensor,
        'mode': mode,
        'temp': temp,
        'co2': co2,
        'rssi': rssi,
        'mac': mac,
        'sender': receiver,
    }


def unavailable(message, retry_after):
    return Response({'error': message}, status=503, headers={'Retry-After': str(retry_after)})


@api_view(['GET'])
@authentication_classes([HistoryAPIKeyAuthentication])
@permission_classes([IsAuthenticated])
@throttle_classes([HistoryKeyRateThrottle])
def sensor_history(request):
    try:
        p = parse_params(request.GET)
    except BadRequest as e:
        return Response({'error': str(e)}, status=400)

    started = time.monotonic()
    with query_slot() as acquired:
        if not acquired:
            return unavailable('다른 조회가 처리 중입니다. 잠시 후 다시 요청하세요.', 2)
        try:
            rows = fetch_rows(p)
        except OperationalError as e:
            if not is_query_canceled(e):
                raise
            logger.warning('history timeout key=%s sensor=%s', request.user.key_id, p['sensor'])
            return unavailable('조회 시간이 초과되었습니다. 기간이나 limit을 줄여서 다시 요청하세요.', 5)
    elapsed_ms = (time.monotonic() - started) * 1000

    has_more = len(rows) > p['limit']
    rows = rows[:p['limit']]
    next_cursor = encode_cursor(rows[-1][5], rows[-1][0]) if has_more else None
    next_url = None
    if next_cursor:
        query = request.GET.copy()
        query['cursor'] = next_cursor
        next_url = f'{request.path}?{urlencode(sorted(query.items()))}'

    logger.info('history key=%s sensor=%s mode=%s rows=%d ms=%.0f',
                request.user.key_id, p['sensor'], p['mode'], len(rows), elapsed_ms)
    return Response({
        'sensor': p['sensor'],
        'mode': p['mode'],
        'start': p['start'],
        'end': p['end'],
        'count': len(rows),
        'rows': [serialize(r) for r in rows],
        'next_cursor': next_cursor,
        'next': next_url,
    })
