import logging
import os
import time

import psutil

logger = logging.getLogger('commerce.perf')
_PROCESS = psutil.Process(os.getpid())


class PerformanceMetricsMiddleware:
    """Measure wall time, CPU time, and RSS memory per dynamic request."""

    SKIP_PREFIXES = ('/static/', '/media/', '/favicon.ico')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(self.SKIP_PREFIXES):
            return self.get_response(request)

        start_wall = time.perf_counter()
        cpu_before = _PROCESS.cpu_times()
        rss_before = _PROCESS.memory_info().rss

        response = self.get_response(request)

        duration_ms = (time.perf_counter() - start_wall) * 1000
        cpu_after = _PROCESS.cpu_times()
        cpu_ms = ((cpu_after.user - cpu_before.user) + (cpu_after.system - cpu_before.system)) * 1000
        rss_after = _PROCESS.memory_info().rss
        rss_mb = rss_after / (1024 * 1024)
        rss_delta_kb = (rss_after - rss_before) / 1024

        response['X-Response-Time-Ms'] = f'{duration_ms:.2f}'
        response['X-CPU-Time-Ms'] = f'{cpu_ms:.2f}'
        response['X-Memory-RSS-MB'] = f'{rss_mb:.2f}'

        variant = getattr(request, 'ab_variant', None)
        cache_hit = getattr(request, 'rec_cache_hit', None)
        if variant:
            response['X-AB-Variant'] = variant
        if cache_hit is not None:
            response['X-Rec-Cache'] = 'HIT' if cache_hit else 'MISS'

        logger.info(
            'PERF %s %s | status=%s | time=%.2fms | cpu=%.2fms | rss=%.2fMB (%+.1fKB) | variant=%s | cache=%s',
            request.method,
            request.path,
            response.status_code,
            duration_ms,
            cpu_ms,
            rss_mb,
            rss_delta_kb,
            variant or '-',
            'HIT' if cache_hit else ('MISS' if cache_hit is False else '-'),
            )
        return response