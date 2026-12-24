from datetime import timedelta
from math import isfinite

from django.conf import settings
from rest_framework import serializers

from .models import PlatformHostSample


class CapacitySampleSerializer(serializers.Serializer):
    memory_bytes = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    cpu_count = serializers.IntegerField(min_value=1, max_value=65536)
    running_containers = serializers.IntegerField(min_value=0, max_value=1000000)


class ComponentSerializer(serializers.Serializer):
    component = serializers.ChoiceField(choices=["hub", "gateway", "database", "redis", "agent", "supervisor", "api", "telegram", "support"])
    containers = serializers.IntegerField(min_value=1, max_value=1000000)
    memory_bytes = serializers.IntegerField(min_value=0, max_value=2**63 - 1, allow_null=True)
    cpu_percent = serializers.FloatField(min_value=0, max_value=6553600, allow_null=True)
    writable_bytes = serializers.IntegerField(min_value=0, max_value=2**63 - 1, allow_null=True, required=False)
    volume_bytes = serializers.IntegerField(min_value=0, max_value=2**63 - 1, allow_null=True, required=False)   # N-260


class HeadroomSerializer(serializers.Serializer):
    available_memory_bytes = serializers.IntegerField(min_value=0, max_value=2**63 - 1)
    load_15m = serializers.FloatField(min_value=0, max_value=1000000)
    disk_total_bytes = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    disk_free_bytes = serializers.IntegerField(min_value=0, max_value=2**63 - 1, required=False)

    def validate_load_15m(self, value):
        if not isfinite(value):
            raise serializers.ValidationError("Carga inválida.")
        return value


def enabled(host):
    return host.capacity_enabled or host.platform_limit is not None or str(host.pk) == str(settings.PLATFORM_AGENT_HOST_ID)


def sample_interval(now):
    return now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)


def record_sample(host, payload, now):
    if not isinstance(payload, dict) or not enabled(host):
        return
    sample = CapacitySampleSerializer(data=payload)
    if not sample.is_valid():
        return
    bucket = sample_interval(now)
    components = ComponentSerializer(data=payload.get("ikahub"), many=True, max_length=9)
    usage = {}
    if payload.get("ikahub") is not None and components.is_valid():
        rows = components.validated_data
        if len({row["component"] for row in rows}) == len(rows):
            usage = {"components": rows, "containers": sum(row["containers"] for row in rows)}
            shared = payload.get("shared_volume_bytes")
            if type(shared) is int and 0 <= shared < 2**63:
                usage["shared_volume_bytes"] = shared
            headroom = HeadroomSerializer(data=payload.get("headroom"))
            if headroom.is_valid():
                readings = headroom.validated_data
                if (readings["available_memory_bytes"] <= sample.validated_data["memory_bytes"]
                        and readings.get("disk_free_bytes", 0) <= readings.get("disk_total_bytes", 0)):
                    usage["headroom"] = readings
    _, created = PlatformHostSample.objects.get_or_create(
        host=host, recorded_at=bucket, defaults={**sample.validated_data, "ikahub": usage},
    )
    if created:
        PlatformHostSample.objects.filter(host=host, recorded_at__lt=bucket - timedelta(days=30)).delete()
    elif usage:
        PlatformHostSample.objects.filter(host=host, recorded_at=bucket, ikahub={}).update(ikahub=usage)


def collection_due(host, now, *, components=False):
    if not enabled(host):
        return False
    samples = PlatformHostSample.objects.filter(host=host, recorded_at=sample_interval(now))
    if components:
        samples = samples.exclude(ikahub={})
    return not samples.exists()
