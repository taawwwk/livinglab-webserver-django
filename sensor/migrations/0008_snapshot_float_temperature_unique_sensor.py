"""지도용 최신 스냅샷(sensor_sensor_check_db, sensor_mobile_check_db) 정리.

1. 센서당 여러 행이 있으면 가장 새 측정 1행만 남긴다 (모바일 스냅샷에 동시 요청으로 생긴 중복이 있었다)
2. temperature를 정수 → 실수로 바꾸고, 남아 있는 스냅샷 기온을 원시 데이터의 소수 값으로 되살린다
3. sensor에 unique를 건다

두 표 모두 수십 행이라 순식간에 끝난다. 원시값 복원은 (sensor, sensing_time) 인덱스를 탄다.
"""
from django.db import migrations, models

DEDUPE = """
DELETE FROM {table} a USING {table} b
WHERE a.sensor = b.sensor
  AND (a.sensing_time < b.sensing_time OR (a.sensing_time = b.sensing_time AND a.id < b.id))
"""

RESTORE = """
UPDATE {table} c SET temperature = round(d.temperature::numeric, 2)
FROM sensor_sensor_data d
WHERE d.sensor = c.sensor AND d.sensing_time = c.sensing_time AND d.mode = '{mode}'
"""


class Migration(migrations.Migration):

    dependencies = [
        ('sensor', '0007_alter_cctvrecording_start_time'),
    ]

    operations = [
        migrations.RunSQL(DEDUPE.format(table='sensor_sensor_check_db'), migrations.RunSQL.noop),
        migrations.RunSQL(DEDUPE.format(table='sensor_mobile_check_db'), migrations.RunSQL.noop),
        migrations.AlterField(
            model_name='sensorcheckdb',
            name='temperature',
            field=models.FloatField(),
        ),
        migrations.AlterField(
            model_name='mobilecheckdb',
            name='temperature',
            field=models.FloatField(),
        ),
        migrations.RunSQL(RESTORE.format(table='sensor_sensor_check_db', mode='direct'), migrations.RunSQL.noop),
        migrations.RunSQL(RESTORE.format(table='sensor_mobile_check_db', mode='mobile'), migrations.RunSQL.noop),
        migrations.AlterField(
            model_name='sensorcheckdb',
            name='sensor',
            field=models.CharField(max_length=100, unique=True),
        ),
        migrations.AlterField(
            model_name='mobilecheckdb',
            name='sensor',
            field=models.CharField(max_length=100, unique=True),
        ),
    ]
