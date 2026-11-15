"""5주차 실습: 팀이 직접 만든 센서 데이터 업로드 API와 조회 화면.

6주차 데이터 분석 실습에서는 아래 data() 뷰로 자기 팀 데이터를 내려받고,
7주차 데이터 수집 실습에서는 같은 upload API로 캠퍼스 센서(opensrc_team1~5) 데이터를 올린다.
저장은 모두 Submission(source='upload') 한 테이블이다.
"""
import datetime
import logging
import re
import time

from django.conf import settings
from django.db import OperationalError
from django.db.models import Count, Max, Q
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from sensor.models import SensorData, SensorLocation
from sensor.query_guard import is_query_canceled, query_slot, rate_limited, statement_timeout

from .common import client_ip, csv_response, fail, get, load_body, ok, to_number
from .models import Submission

logger = logging.getLogger('opensrc')

# 물리적으로 불가능한 값 표시용. 거절하지는 않는다 — 팀이 직접 만든 센서라
# 초기 이상값도 실습 데이터의 일부다.
RANGES = [
    ('temp', 'temp', -40, 85),
    ('humidity', 'humidity', 0, 100),
    # 팀마다 AQI 정의가 다를 수 있어 (1~5 지수, 0~500 IAQ 등) 넓게 잡는다
    ('AQI', 'aqi', 0, 500),
    ('TVOC', 'tvoc', 0, 60000),
    ('eCO2', 'eco2', 400, 60000),
    ('lat', 'lat', -90, 90),
    ('lon', 'lon', -180, 180),
]
# 2020-01-01 이후 ~ 하루 뒤까지. 학생 Pi에 RTC가 없어 시계가 틀어지는 경우를 잡는다.
TS_MIN = 1577836800
TS_FUTURE_MARGIN = 86400

REQUIRED = [
    ('sensor', str), ('mac', str), ('sender', str),
    ('temp', float), ('humidity', float), ('AQI', int), ('TVOC', int), ('eCO2', int),
    ('timestamp', int), ('lat', float), ('lon', float),
]
# 7주차에 추가된 선택 필드. 5주차 앱은 안 보내므로 없어도 저장은 하되 경고를 남긴다.
# (중간평가 유효 데이터 판정은 opensrc/grading.py — rssi가 없거나 0, -100~0 밖이면 무효)
RSSI_MIN, RSSI_MAX = -100, 0


def team_keys():
    """{'Team 1': 'opensrc-team 1', ...}"""
    return {f'Team {n}': f'opensrc-team {n}' for n in range(1, settings.OPENSRC_TEAM_COUNT + 1)}


def _normalize(value):
    return re.sub(r'\s+', '', str(value or '')).lower()


def team_for_key(key):
    """공백과 대소문자 차이는 무시하고 팀을 찾는다."""
    given = _normalize(key)
    for team, valid in team_keys().items():
        if given == _normalize(valid):
            return team
    return None


def team_number(team):
    """'Team 3' → 3"""
    return int(re.search(r'\d+', team).group())


def parse_team_no(value):
    """body의 team: 3, "3", "Team 3", "team3", "3팀" 모두 허용. 못 읽으면 None."""
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if float(value).is_integer() else None
    match = re.fullmatch(r'\s*(?:team\s*)?(\d+)\s*(?:팀)?\s*', str(value), re.IGNORECASE)
    return int(match.group(1)) if match else None


@csrf_exempt
@require_POST
def upload(request):
    body = load_body(request)
    if body is None:
        return fail('body를 JSON으로 파싱할 수 없습니다')

    team = team_for_key(get(body, 'key'))
    if team is None:
        return fail('key가 올바르지 않습니다 (팀별로 발급된 key를 사용하세요)')

    # team은 선택. 보냈다면 key가 가리키는 팀과 같아야 한다 (다른 팀 key를 쓰면 바로 알 수 있게)
    team_no = team_number(team)
    given_team = get(body, 'team')
    if given_team not in (None, ''):
        given_no = parse_team_no(given_team)
        if given_no is None:
            return fail(f'team은 1~{settings.OPENSRC_TEAM_COUNT} 사이의 정수여야 합니다 (받은 값: "{given_team}")')
        if given_no != team_no:
            return fail(f'key는 {team}의 것인데 team은 "{given_team}"입니다')

    values, missing = {}, []
    for field, cast in REQUIRED:
        raw = get(body, field)
        if cast is str:
            value = str(raw).strip() if raw is not None else ''
        else:
            value = to_number(raw, cast)
        if value is None or value == '':
            missing.append(field)
        else:
            values[field] = value
    if missing:
        return fail('필수 값이 없거나 형식이 잘못되었습니다: ' + ', '.join(missing))

    rssi_raw = get(body, 'rssi')
    rssi = to_number(rssi_raw, int)

    sub = Submission(
        source=Submission.SOURCE_UPLOAD,
        team=team,
        team_no=team_no,
        sensor=values['sensor'][:100],
        mac=values['mac'][:32],
        sender=values['sender'][:100],
        client_ip=client_ip(request),
        temp=values['temp'], humidity=values['humidity'], aqi=values['AQI'],
        tvoc=values['TVOC'], eco2=values['eCO2'], timestamp=values['timestamp'],
        lat=values['lat'], lon=values['lon'],
        rssi=rssi,
    )

    out_of_range = [key for key, field, low, high in RANGES if not low <= getattr(sub, field) <= high]
    if not TS_MIN <= sub.timestamp <= time.time() + TS_FUTURE_MARGIN:
        out_of_range.append('timestamp')
    if rssi is not None and not RSSI_MIN <= rssi <= RSSI_MAX:
        out_of_range.append('rssi')

    warnings = []
    if rssi is None:
        warnings.append('rssi 없음' if rssi_raw in (None, '') else f'rssi 형식 오류 ("{rssi_raw}")')
    if out_of_range:
        sub.status = Submission.STATUS_OUT_OF_RANGE
        warnings.insert(0, '범위를 벗어난 값: ' + ', '.join(out_of_range))
    else:
        sub.status = Submission.STATUS_OK
    sub.detail = '; '.join(warnings)[:255]
    sub.save()

    if sub.status == Submission.STATUS_OUT_OF_RANGE:
        # rssi 누락은 7주차 전 앱이 전부 해당해 행마다 찍으면 로그가 가득 차므로 detail 에만 남긴다
        logger.info(f'opensrc team upload out of range: team={team} detail={sub.detail}')
    response = {
        'result': 'Success',
        'message': f'Data received from {team} successfully!',
        'received_data': {'team': team, 'sensor': sub.sensor},
        'status': sub.status,
        'detail': sub.detail,
    }
    if rssi is None:
        # 7주차 중간평가: rssi가 없으면 저장은 되지만 유효 데이터로 인정되지 않는다
        response['warning'] = 'rssi가 없어 중간평가 유효 데이터로 인정되지 않습니다 (-100~0 정수)'
    return ok(response)


def _serialize(s):
    return {
        'received_at': timezone.localtime(s.received_at).strftime('%Y-%m-%d %H:%M:%S'),
        'team': s.team,
        'sensor': s.sensor,
        'mac': s.mac,
        'temp': s.temp,
        'humidity': s.humidity,
        'AQI': s.aqi,
        'TVOC': s.tvoc,
        'eCO2': s.eco2,
        'timestamp': s.timestamp,
        'lat': s.lat,
        'lon': s.lon,
        'rssi': s.rssi,
        'sender': s.sender,
        'status': s.status,
        'detail': s.detail,
    }


def uploads():
    return Submission.objects.filter(source=Submission.SOURCE_UPLOAD)


def _filtered(request):
    qs = uploads()
    team = request.GET.get('team')
    if team:
        qs = qs.filter(team=team)
    status = request.GET.get('status')
    if status:
        qs = qs.filter(status=status)
    return qs


@require_GET
def page(request):
    return render(request, 'opensrc/teams.html')


@require_GET
def latest(request):
    try:
        limit = min(max(int(request.GET.get('limit', 100)), 1), 1000)
    except ValueError:
        limit = 100
    return JsonResponse({'rows': [_serialize(s) for s in _filtered(request)[:limit]]})


@require_GET
def summary(request):
    rows = {
        r['team']: r for r in uploads().values('team').annotate(
            total=Count('id'),
            normal=Count('id', filter=Q(status=Submission.STATUS_OK)),
            sensors=Count('mac', distinct=True),
            last=Max('received_at'),
        )
    }
    # 아직 전송이 없는 팀도 0건으로 보여준다
    teams = []
    for team in team_keys():
        r = rows.get(team)
        teams.append({
            'team': team,
            'total': r['total'] if r else 0,
            'normal': r['normal'] if r else 0,
            'sensors': r['sensors'] if r else 0,
            'last': timezone.localtime(r['last']).strftime('%Y-%m-%d %H:%M:%S') if r else None,
        })
    return JsonResponse({'teams': teams})


@require_GET
def export_csv(request):
    header = ['received_at', 'team', 'sensor', 'mac', 'temp', 'humidity', 'AQI', 'TVOC',
              'eCO2', 'timestamp', 'lat', 'lon', 'rssi', 'sender', 'status', 'detail']
    filename = f"opensrc_teams_{request.GET.get('team') or 'all'}.csv".replace(' ', '_')
    return csv_response(header, _filtered(request).order_by('received_at'), _serialize, filename)


# ---------------------------------------------------------------------------
# 6주차 데이터 분석 실습용 조회 API
# ---------------------------------------------------------------------------

# values()로 가져올 DB 컬럼. 수만 행을 다루므로 필요한 것만 꺼낸다.
DATA_COLUMNS = ['received_at', 'team', 'sensor', 'mac', 'temp', 'humidity', 'aqi', 'tvoc',
                'eco2', 'timestamp', 'lat', 'lon', 'rssi', 'sender', 'status']
DATA_HEADER = ['received_at', 'team', 'sensor', 'mac', 'temp', 'humidity', 'AQI', 'TVOC',
               'eCO2', 'timestamp', 'lat', 'lon', 'rssi', 'sender', 'status']
DATE_FORMATS = ['%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d']


def _data_row(v):
    """values() 딕셔너리 → 응답 한 행. 업로드된 원본값을 그대로 내보낸다."""
    return {
        'received_at': timezone.localtime(v['received_at']).strftime('%Y-%m-%d %H:%M:%S'),
        'team': v['team'],
        'sensor': v['sensor'],
        'mac': v['mac'],
        'temp': v['temp'],
        'humidity': v['humidity'],
        'AQI': v['aqi'],
        'TVOC': v['tvoc'],
        'eCO2': v['eco2'],
        'timestamp': v['timestamp'],
        'lat': v['lat'],
        'lon': v['lon'],
        'rssi': v['rssi'],
        'sender': v['sender'],
        'status': v['status'],
    }


def _retry_later(message, http_status, retry_after):
    resp = fail(message, http_status)
    resp['Retry-After'] = str(retry_after)
    return resp


def _parse_bound(value, is_end):
    """KST 문자열 → aware datetime. 날짜만 주면 end는 그날 끝까지 포함한다."""
    text = str(value).strip()
    for fmt in DATE_FORMATS:
        try:
            parsed = datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
        if is_end and fmt == '%Y-%m-%d':
            parsed += datetime.timedelta(days=1)  # 그날 23:59:59까지 포함
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return None


@require_GET
def data(request):
    """팀 키로 자기 팀 데이터를 조회한다 (6주차 pandas 실습용)."""
    team = team_for_key(request.GET.get('key'))
    if team is None:
        return fail('key가 올바르지 않습니다 (팀별로 발급된 key를 사용하세요)')

    # 팀 key가 강의자료에 공개돼 있으므로 key 하나로 서버를 두드리지 못하게 한다
    per_minute = settings.OPENSRC_DATA_RATE_PER_MIN
    retry_after = rate_limited('opensrc_data', team, per_minute)
    if retry_after:
        return _retry_later(f'호출이 너무 잦습니다. 팀당 1분에 {per_minute}회까지입니다. '
                            f'{retry_after}초 뒤에 다시 요청하세요', 429, retry_after)

    source = _normalize(request.GET.get('source'))
    if source == 'lab':
        return _lab_data(request, team)
    if source not in ('', 'team'):
        return fail('source는 생략하거나 "lab"이어야 합니다')

    qs = uploads()
    scope = request.GET.get('team')
    if not scope:
        qs = qs.filter(team=team)
    elif _normalize(scope) == 'all':
        team = 'all'  # 7주차 팀 간 비교용
    elif _normalize(scope) == _normalize(team):
        qs = qs.filter(team=team)
    else:
        return fail(f'team은 생략하거나 "all" 또는 "{team}"이어야 합니다')

    for param, is_end in (('start', False), ('end', True)):
        value = request.GET.get(param)
        if not value:
            continue
        bound = _parse_bound(value, is_end)
        if bound is None:
            return fail(f'{param} 형식이 올바르지 않습니다: "{value}" '
                        '(예: 2026-10-01 또는 "2026-10-01 13:00")')
        qs = qs.filter(**{f'received_at__{"lt" if is_end else "gte"}': bound})

    qs = qs.order_by('received_at').values(*DATA_COLUMNS)

    if (request.GET.get('format') or 'json').lower() == 'csv':
        filename = f'opensrc_{team}.csv'.replace(' ', '_')
        return csv_response(DATA_HEADER, qs, _data_row, filename)

    rows = [_data_row(v) for v in qs.iterator(chunk_size=2000)]
    return ok({'team': team, 'count': len(rows), 'data': rows})


# ---------------------------------------------------------------------------
# source=lab: 연구실(리빙랩) 센서 원본 데이터 (팀마다 배정된 센서 1대)
# ---------------------------------------------------------------------------
# sensor_sensor_data에는 서버 수신 시각 컬럼이 없고 센서가 보낸 sensing_time만 있다.
# 그래서 received_at도 sensing_time을 KST로 바꾼 값이며, 기간 필터·정렬도 sensing_time 기준이다.
# 습도·AQI·TVOC는 연구실 센서가 측정하지 않아 내보내지 않는다.
LAB_COLUMNS = ['sensor', 'mac', 'receiver', 'temperature', 'co2', 'sensing_time']
LAB_HEADER = ['received_at', 'sensor', 'mac', 'temp', 'co2', 'timestamp', 'lat', 'lon', 'sender']
# 10초 간격이라 하루 8,640행. 응답을 메모리에 다 올리므로 기간 상한을 둔다.
# 2026-11-15 실측(센서 1대): 31일 = 25만 행·JSON 55 MB·4.4초·worker 메모리 270 MB → 4건만 겹쳐도
# worker 4개가 다 묶여 센서 수신이 멈췄다. 7일이면 약 6만 행·1초 남짓이다.
LAB_DEFAULT_DAYS = 7
LAB_MAX_DAYS = 7


def _lab_row(v, lat, lon):
    return {
        'received_at': timezone.localtime(
            datetime.datetime.fromtimestamp(v['sensing_time'], tz=datetime.timezone.utc)
        ).strftime('%Y-%m-%d %H:%M:%S'),
        'sensor': v['sensor'],
        'mac': v['mac'],
        'temp': v['temperature'],
        'co2': v['co2'],
        'timestamp': v['sensing_time'],
        'lat': lat,
        'lon': lon,
        'sender': v['receiver'],
    }


def _lab_data(request, team):
    bounds = {}
    for param, is_end in (('start', False), ('end', True)):
        value = request.GET.get(param)
        if not value:
            continue
        bounds[param] = _parse_bound(value, is_end)
        if bounds[param] is None:
            return fail(f'{param} 형식이 올바르지 않습니다: "{value}" '
                        '(예: 2026-10-01 또는 "2026-10-01 13:00")')

    # 기간을 안 주면 최근 14일. 한쪽만 주면 나머지는 그 기준으로 채운다.
    end = bounds.get('end') or timezone.now()
    start = bounds.get('start') or end - datetime.timedelta(days=LAB_DEFAULT_DAYS)
    if end - start > datetime.timedelta(days=LAB_MAX_DAYS):
        return fail(f'source=lab은 한 번에 최대 {LAB_MAX_DAYS}일까지 조회할 수 있습니다. '
                    '기간을 나눠서 요청하세요')

    # 팀 키로 센서가 정해진다. 학생이 쿼리로 센서를 고를 수는 없다.
    sensor = settings.OPENSRC_LAB_SENSOR_BY_TEAM.get(team, settings.OPENSRC_LAB_SENSOR)
    location = SensorLocation.objects.filter(sensor=sensor).values('latitude', 'longitude').first()
    lat, lon = (location['latitude'], location['longitude']) if location else (None, None)

    # (sensor, sensing_time) 인덱스를 그대로 탄다
    qs = (SensorData.objects
          .filter(sensor=sensor, sensing_time__gte=start.timestamp(), sensing_time__lt=end.timestamp())
          .order_by('sensing_time')
          .values(*LAB_COLUMNS))

    # sensor_sensor_data 조회는 텀 프로젝트 조회 API와 같은 동시 실행 자리·시간 상한 안에서만 한다
    with query_slot() as acquired:
        if not acquired:
            return _retry_later('다른 조회가 처리 중입니다. 잠시 후 다시 요청하세요', 503, 2)
        try:
            with statement_timeout():
                values = list(qs)
        except OperationalError as e:
            if not is_query_canceled(e):
                raise
            logger.warning('opensrc lab data timeout team=%s sensor=%s', team, sensor)
            return _retry_later('조회 시간이 초과되었습니다. 기간을 줄여서 다시 요청하세요', 503, 5)

    def row(v):
        return _lab_row(v, lat, lon)

    if (request.GET.get('format') or 'json').lower() == 'csv':
        filename = f'opensrc_lab_{sensor}.csv'.replace(' ', '_')
        return csv_response(LAB_HEADER, values, row, filename)

    rows = [row(v) for v in values]
    return ok({'source': 'lab', 'sensor': sensor, 'count': len(rows), 'data': rows})
