import time

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import FallbackProvider, LLMIncident
from . import router


def _is_admin(user):
    return user.is_staff or user.is_superuser


def _inc(i):
    return {
        'id': i.id, 'provider': i.provider, 'model': i.model,
        'started_at': i.started_at, 'resolved_at': i.resolved_at,
        'last_error': i.last_error, 'fail_count': i.fail_count,
        'fallback_count': i.fallback_count, 'lost_count': i.lost_count,
        'served_by': i.served_by,
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def llm_status(request):
    if not _is_admin(request.user):
        return Response({'detail': 'Ruxsat yo\'q'}, status=403)
    from apps.chat.rag import _cfg
    cfg = _cfg()
    open_inc = LLMIncident.objects.filter(resolved_at__isnull=True).first()
    providers = []
    for fp in FallbackProvider.objects.all():
        key = router.resolve_key(fp, cfg)
        providers.append({
            'id': fp.id, 'name': fp.name, 'model': fp.model, 'priority': fp.priority,
            'enabled': fp.enabled, 'has_key': bool(key),
            'key_shared': bool(key) and not fp.api_key,
            'key_hint': (fp.api_key[:4] + '…' + fp.api_key[-4:]) if len(fp.api_key) > 12 else '',
            'is_local': 'localhost' in fp.base_url,
            'signup_url': fp.signup_url,
            'last_ok_at': fp.last_ok_at, 'last_error_at': fp.last_error_at,
            'last_error': fp.last_error,
        })
    return Response({
        'primary': {'provider': cfg.llm_provider, 'model': cfg.llm_model,
                    'status': 'down' if open_inc else 'ok'},
        'open_incident': _inc(open_inc) if open_inc else None,
        'providers': providers,
        'active_fallbacks': sum(1 for p in providers if p['enabled'] and p['has_key']),
        'incidents': [_inc(i) for i in LLMIncident.objects.all()[:10]],
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def llm_test(request):
    """Bitta provayderga qisqa so'rov yuborib tekshiradi."""
    if not _is_admin(request.user):
        return Response({'detail': 'Ruxsat yo\'q'}, status=403)
    from apps.chat.rag import _cfg, primary_call
    cfg = _cfg()
    msgs = [{'role': 'user', 'content': "Bir so'z bilan javob ber: Salom"}]
    target = request.data.get('target')
    t0 = time.monotonic()
    try:
        if target == 'primary':
            answer, _ = primary_call(msgs, cfg, max_tokens=200)
            answer = router._clean(answer)
            router._uncool(f'primary:{cfg.llm_provider}:{cfg.llm_model}')
            router._safe(router._resolve_incidents, cfg)
        else:
            fp = FallbackProvider.objects.get(pk=int(target))
            key = router.resolve_key(fp, cfg)
            if not key:
                return Response({'ok': False, 'error': 'API kalit kiritilmagan'})
            try:
                answer, _ = router.call_openai_compat(
                    fp.base_url, key, fp.model, msgs, cfg.llm_temperature,
                    200, timeout=fp.timeout)
            except Exception as e:
                router._mark(fp, False, router._short(e))
                raise
            router._mark(fp, True)
            router._uncool(f'fb:{fp.pk}')
        return Response({'ok': True, 'answer': answer[:200],
                         'seconds': round(time.monotonic() - t0, 1)})
    except FallbackProvider.DoesNotExist:
        return Response({'ok': False, 'error': 'Topilmadi'}, status=404)
    except Exception as e:
        return Response({'ok': False, 'error': router._short(e),
                         'seconds': round(time.monotonic() - t0, 1)})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def llm_provider_update(request, pk):
    if not _is_admin(request.user):
        return Response({'detail': 'Ruxsat yo\'q'}, status=403)
    try:
        fp = FallbackProvider.objects.get(pk=pk)
    except FallbackProvider.DoesNotExist:
        return Response({'detail': 'Topilmadi'}, status=404)
    d = request.data
    fields = []
    if 'api_key' in d:
        fp.api_key = (d['api_key'] or '').strip(); fields.append('api_key')
    if 'model' in d and (d['model'] or '').strip():
        fp.model = d['model'].strip(); fields.append('model')
    if 'enabled' in d:
        fp.enabled = bool(d['enabled']); fields.append('enabled')
    if fields:
        fp.save(update_fields=fields)
        router._uncool(f'fb:{fp.pk}')
    return Response({'ok': True})
