"""큰 테이블(sensor_sensor_data)을 읽는 공개 API가 함께 쓰는 보호 장치.

센서 수신(GET /sensor/sensing/)과 조회 API가 같은 gunicorn worker 4개를 나눠 쓴다. 조회가 worker를
오래 붙잡으면 그동안 센서 데이터가 유실되므로, 무거운 조회는 아래 장치 안에서만 실행한다.
지금 쓰는 곳: sensor/history.py(텀 프로젝트 조회 API), opensrc/team_views.py(6주차 source=lab).

- query_slot(): 모든 API를 합친 동시 실행 상한 (HEAVY_QUERY_MAX_CONCURRENT)
- statement_timeout(): DB 쿼리 시간 상한 (HEAVY_QUERY_TIMEOUT_MS)
- rate_limited(): DRF 밖의 일반 뷰에서 쓰는 분당 호출 횟수 제한
"""
import fcntl
import os
import time
from contextlib import contextmanager

from django.conf import settings
from django.core.cache import caches
from django.db import OperationalError, connection, transaction

QUERY_CANCELED = '57014'  # Postgres: statement_timeout으로 끊긴 쿼리


@contextmanager
def query_slot():
    """빈 자리(잠금 파일)를 하나 잡으면 True, 모두 사용 중이면 False를 넘긴다.

    worker 프로세스 사이에서 파일 잠금으로 센다. 자리가 없을 때 기다리지 않는 이유는, 기다리는 동안
    worker가 묶여 센서 수신을 못 받기 때문이다. flock은 프로세스가 죽으면 커널이 풀어 주므로
    worker가 비정상 종료돼도 자리가 영영 잠기지 않는다.
    """
    slot_dir = settings.HEAVY_QUERY_SLOT_DIR
    os.makedirs(slot_dir, exist_ok=True)
    for i in range(settings.HEAVY_QUERY_MAX_CONCURRENT):
        fd = os.open(os.path.join(slot_dir, f'slot{i}.lock'), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        try:
            yield True
        finally:
            os.close(fd)  # 닫으면 잠금도 풀린다
        return
    yield False


@contextmanager
def statement_timeout(ms=None):
    """블록 안의 쿼리마다 시간 상한을 건다. 넘으면 OperationalError(is_query_canceled)가 난다.

    SET LOCAL은 트랜잭션이 끝나면 사라지지만, 바깥에 이미 트랜잭션이 있으면(테스트 등) 이 블록이
    savepoint가 되어 설정이 남으므로 정상 종료 시 직접 되돌린다. 에러로 끝나면 savepoint 롤백으로 되돌아간다.
    """
    if ms is None:
        ms = settings.HEAVY_QUERY_TIMEOUT_MS
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute('SET LOCAL statement_timeout = %s', [int(ms)])
        yield
        with connection.cursor() as cur:
            cur.execute('SET LOCAL statement_timeout = DEFAULT')


def is_query_canceled(exc):
    return isinstance(exc, OperationalError) and getattr(exc.__cause__, 'pgcode', None) == QUERY_CANCELED


def rate_limited(scope, ident, per_minute):
    """이번 분에 per_minute회를 넘었으면 다음 분까지 남은 초, 아니면 0.

    분 단위 고정 창으로 센다. 파일 캐시의 incr는 프로세스 사이에서 원자적이지 않아 동시 요청이 몰리면
    한도를 조금 넘길 수 있지만, 폭주를 막는 용도로는 충분하다.
    """
    now = time.time()
    window = int(now // 60)
    cache = caches[settings.API_THROTTLE_CACHE]
    key = f'rate:{scope}:{str(ident).replace(" ", "_")}:{window}'
    cache.add(key, 0, timeout=120)
    try:
        count = cache.incr(key)
    except ValueError:  # 그 사이 만료됐으면 새로 센다
        cache.set(key, 1, timeout=120)
        count = 1
    if count > per_minute:
        return int(60 - now % 60) + 1
    return 0
