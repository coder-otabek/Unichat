import logging
import threading
from django.conf import settings
from django.core.mail import send_mail

log = logging.getLogger(__name__)


def _site():
    return getattr(settings, 'SITE_TITLE', 'UniChat')


def send_verification_code(email, code):
    """Sinxron yuboriladi — xato bo'lsa foydalanuvchiga aytish kerak"""
    send_mail(
        subject=f'{_site()} — tasdiqlash kodi: {code}',
        message=(f"Assalomu alaykum!\n\n{_site()} da ro'yxatdan o'tish uchun tasdiqlash kodingiz:\n\n"
                 f"    {code}\n\nKod 15 daqiqa amal qiladi. Agar siz so'ramagan bo'lsangiz, "
                 f"bu xatni e'tiborsiz qoldiring."),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
    )


def send_welcome_async(email, full_name):
    """Fon rejimida — login javobini kechiktirmaydi"""
    def _run():
        try:
            send_mail(
                subject=f'{_site()} ga xush kelibsiz!',
                message=(f"Assalomu alaykum, {full_name}!\n\nSiz {_site()} da Google hisobingiz orqali "
                         f"muvaffaqiyatli ro'yxatdan o'tdingiz ({email}).\n\nAgar bu siz bo'lmasangiz, "
                         f"administratorga xabar bering."),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[email],
            )
        except Exception:
            log.exception('Xush kelibsiz xatini yuborib bo\'lmadi: %s', email)
    threading.Thread(target=_run, daemon=True).start()
