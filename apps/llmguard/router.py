"""
LLM zaxira tizimi.

Asosiy provayder (SiteSettings.llm_provider — odatda Groq) har doim birinchi
sinaladi. U xato bersagina FallbackProvider ro'yxati navbat bilan sinaladi,
oxirida lokal Ollama. Uzilish LLMIncident sifatida yoziladi va admin panelda
ko'rinadi; TELEGRAM_BOT_TOKEN + TELEGRAM_ADMIN_CHAT_ID berilgan bo'lsa
Telegramga ham xabar yuboriladi.
"""
import logging
import os
import re
import threading
import time

from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)

PRIMARY_TIMEOUT = 30    # asosiy provayder uchun, soniya
TOTAL_BUDGET    = 105   # gunicorn --timeout 120 dan kam bo'lishi shart
COOLDOWN        = 60    # xato bergan provayder shuncha vaqt o'tkazib yuboriladi

ALL_FAILED_MSG = ("Hozir AI xizmatlari vaqtincha band. "
                  "Iltimos, bir necha daqiqadan so'ng qayta urinib ko'ring.")

# Provayder xostiga qarab SiteSettings dagi kalitni qayta ishlatamiz
_SHARED_KEYS = {
    'api.groq.com':   'groq_api_key',
    'openrouter.ai':  'openrouter_api_key',
    'api.deepseek.com': 'deepseek_api_key',
    'api.together.xyz': 'together_api_key',
    'api.openai.com': 'openai_api_key',
}

_cooldown = {}           # provayder kaliti -> qachongacha o'tkazib yuboriladi
_lock = threading.Lock()
_THINK_RE = re.compile(r'<think>.*?</think>\s*', re.S)


class AllProvidersFailed(RuntimeError):
    pass


def _cooling(key):
    with _lock:
        return _cooldown.get(key, 0) > time.time()


def _cool(key):
    with _lock:
        _cooldown[key] = time.time() + COOLDOWN


def _uncool(key):
    with _lock:
        _cooldown.pop(key, None)


def _short(e):
    s = f'{type(e).__name__}: {e}'
    return s[:500]


def resolve_key(fp, cfg):
    if fp.api_key:
        return fp.api_key
    for host, attr in _SHARED_KEYS.items():
        if host in fp.base_url:
            return getattr(cfg, attr, '') or ''
    return ''


def _clean(text):
    text = _THINK_RE.sub('', text or '').strip()
    if not text:
        raise ValueError("Bo'sh javob qaytdi")
    return text


def call_openai_compat(base_url, api_key, model, msgs, temperature, max_tokens, timeout):
    from openai import OpenAI
    client = OpenAI(api_key=api_key or 'no-key', base_url=base_url,
                    timeout=timeout, max_retries=0)
    extra = {}
    if 'generativelanguage.googleapis.com' in (base_url or ''):
        # Gemini "o'ylash" tokenlari max_tokens ni yeb qo'ymasin
        extra['reasoning_effort'] = 'low'
    elif ':11434' in (base_url or ''):
        # Ollama qwen3: o'ylash rejimisiz 5-10 marta tezroq
        extra['reasoning_effort'] = 'none'
    r = client.chat.completions.create(
        model=model, messages=msgs, temperature=temperature,
        max_tokens=max_tokens, **extra)
    text = _clean(r.choices[0].message.content)
    return text, (r.usage.total_tokens if r.usage else 0)


# ── Uzilishlarni yozish ──────────────────────────────────────────

def _open_incident(cfg, err):
    from .models import LLMIncident
    inc = LLMIncident.objects.filter(resolved_at__isnull=True).first()
    if inc:
        LLMIncident.objects.filter(pk=inc.pk).update(
            fail_count=F('fail_count') + 1, last_error=err)
        return inc.pk
    inc = LLMIncident.objects.create(
        provider=cfg.llm_provider, model=cfg.llm_model, last_error=err, fail_count=1)
    notify(f"⚠️ UniChat: asosiy AI ({cfg.llm_provider} / {cfg.llm_model}) ishlamay qoldi.\n"
           f"Zaxira provayderlar ishga tushdi.\nXato: {err[:300]}")
    return inc.pk


def _incident_served(inc_pk, served_by):
    from .models import LLMIncident
    if inc_pk is None:
        inc = LLMIncident.objects.filter(resolved_at__isnull=True).first()
        if not inc:
            return
        inc_pk = inc.pk
    LLMIncident.objects.filter(pk=inc_pk).update(
        fallback_count=F('fallback_count') + 1, served_by=served_by)


def _incident_lost(inc_pk):
    from .models import LLMIncident
    qs = LLMIncident.objects.filter(pk=inc_pk) if inc_pk else \
        LLMIncident.objects.filter(resolved_at__isnull=True)
    qs.update(lost_count=F('lost_count') + 1)


def _resolve_incidents(cfg):
    from .models import LLMIncident
    open_qs = LLMIncident.objects.filter(resolved_at__isnull=True)
    if not open_qs.exists():
        return
    inc = open_qs.first()
    n = open_qs.update(resolved_at=timezone.now())
    if n:
        mins = int((timezone.now() - inc.started_at).total_seconds() // 60)
        notify(f"✅ UniChat: asosiy AI ({cfg.llm_provider}) qayta ishlayapti. "
               f"Uzilish ~{mins} daqiqa davom etdi, zaxira {inc.fallback_count} ta javob berdi.")


def _mark(fp, ok, err=''):
    from .models import FallbackProvider
    now = timezone.now()
    if ok:
        FallbackProvider.objects.filter(pk=fp.pk).update(last_ok_at=now)
    else:
        FallbackProvider.objects.filter(pk=fp.pk).update(last_error_at=now, last_error=err)


def _safe(fn, *a):
    """Hisob yozish xatosi foydalanuvchi javobini buzmasin."""
    try:
        return fn(*a)
    except Exception as e:
        logger.warning(f'llmguard yozuv xatosi: {e}')
        return None


def notify(text):
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    chat  = os.environ.get('TELEGRAM_ADMIN_CHAT_ID', '')
    logger.warning(text)
    if not (token and chat):
        return

    def _send():
        try:
            import json
            import urllib.request
            req = urllib.request.Request(
                f'https://api.telegram.org/bot{token}/sendMessage',
                data=json.dumps({'chat_id': chat, 'text': text}).encode(),
                headers={'Content-Type': 'application/json'})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:
            logger.warning(f'Telegram xabar yuborilmadi: {e}')
    threading.Thread(target=_send, daemon=True).start()


# ── Asosiy kirish nuqtasi ────────────────────────────────────────

def complete(msgs, cfg, primary_call):
    """
    primary_call() -> (answer, tokens) — mavjud asosiy provayder chaqiruvi.
    Qaytaradi: (answer, tokens).
    """
    from .models import FallbackProvider

    start = time.monotonic()
    primary_key = f'primary:{cfg.llm_provider}:{cfg.llm_model}'
    inc_pk = None

    if not _cooling(primary_key):
        try:
            answer, tokens = primary_call()
            answer = _clean(answer)
            _uncool(primary_key)
            _safe(_resolve_incidents, cfg)
            return answer, tokens
        except Exception as e:
            err = _short(e)
            logger.error(f'Asosiy LLM xatosi ({cfg.llm_provider}): {err}')
            _cool(primary_key)
            inc_pk = _safe(_open_incident, cfg, err)

    try:
        providers = list(FallbackProvider.objects.filter(enabled=True))
    except Exception as e:
        logger.error(f'Zaxira ro\'yxatini o\'qib bo\'lmadi: {e}')
        providers = []

    errors = []
    for fp in providers:
        key = resolve_key(fp, cfg)
        if not key:
            continue
        ck = f'fb:{fp.pk}'
        if _cooling(ck):
            continue
        left = TOTAL_BUDGET - (time.monotonic() - start)
        if left < 5:
            break
        try:
            answer, tokens = call_openai_compat(
                fp.base_url, key, fp.model, msgs,
                cfg.llm_temperature, cfg.llm_max_tokens,
                timeout=min(fp.timeout, left))
            _uncool(ck)
            _safe(_mark, fp, True)
            _safe(_incident_served, inc_pk, fp.name)
            logger.info(f'Zaxira javob: {fp.name} / {fp.model}')
            return answer, tokens
        except Exception as e:
            err = _short(e)
            errors.append(f'{fp.name}: {err}')
            logger.warning(f'Zaxira xatosi {fp.name}: {err}')
            _cool(ck)
            _safe(_mark, fp, False, err)

    _safe(_incident_lost, inc_pk)
    logger.error('Barcha LLM provayderlar ishlamadi: ' + ' | '.join(errors))
    raise AllProvidersFailed(ALL_FAILED_MSG)
