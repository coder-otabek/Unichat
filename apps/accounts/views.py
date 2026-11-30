from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from django.conf import settings
import logging
import secrets
from datetime import timedelta
from django.contrib.auth.hashers import make_password, check_password
from django.db import transaction
from django.utils import timezone
from .emails import send_verification_code, send_welcome_async
from .models import User, EmailVerification
from .serializers import RegisterSerializer, LoginSerializer, UserSerializer, tokens_for

log = logging.getLogger(__name__)


CODE_TTL      = timedelta(minutes=15)
RESEND_AFTER  = timedelta(seconds=60)
MAX_ATTEMPTS  = 5


@api_view(['POST'])
def register(request):
    """1-qadam: ma'lumotlarni tekshirib, emailga 6 xonali kod yuboradi"""
    s = RegisterSerializer(data=request.data)
    s.is_valid(raise_exception=True)
    email = s.validated_data['email']

    old = EmailVerification.objects.filter(email=email).first()
    if old and timezone.now() - old.created_at < RESEND_AFTER:
        wait = int((RESEND_AFTER - (timezone.now() - old.created_at)).total_seconds()) + 1
        return Response({'detail': f'Kod yuborilgan. Qayta yuborish uchun {wait} soniya kuting.',
                         'need_code': True, 'email': email}, status=429)

    code = f'{secrets.randbelow(1_000_000):06d}'
    try:
        send_verification_code(email, code)
    except Exception:
        log.exception('Tasdiqlash kodini yuborib bo\'lmadi: %s', email)
        return Response({'detail': "Emailga kod yuborib bo'lmadi. Email manzilini tekshiring yoki keyinroq urinib ko'ring."},
                        status=503)

    EmailVerification.objects.update_or_create(email=email, defaults={
        'full_name': s.validated_data['full_name'],
        'password':  make_password(s.validated_data['password']),
        'code_hash': make_password(code),
        'attempts':  0,
    })
    return Response({'need_code': True, 'email': email,
                     'detail': f'{email} manziliga tasdiqlash kodi yuborildi'}, status=202)


@api_view(['POST'])
def register_verify(request):
    """2-qadam: kodni tekshirib, hisobni yaratadi"""
    email = (request.data.get('email') or '').strip().lower()
    code  = (request.data.get('code') or '').strip()
    v = EmailVerification.objects.filter(email=email).first()
    if not v or timezone.now() - v.created_at > CODE_TTL:
        return Response({'detail': "Kod muddati o'tgan. Qaytadan ro'yxatdan o'ting."}, status=400)
    if v.attempts >= MAX_ATTEMPTS:
        v.delete()
        return Response({'detail': "Urinishlar soni tugadi. Qaytadan ro'yxatdan o'ting."}, status=400)
    if not check_password(code, v.code_hash):
        v.attempts += 1
        v.save(update_fields=['attempts'])
        return Response({'detail': "Kod noto'g'ri"}, status=400)

    with transaction.atomic():
        if User.objects.filter(email__iexact=email).exists():
            v.delete()
            return Response({'detail': "Bu email allaqachon ro'yxatdan o'tgan"}, status=400)
        user = User(email=email, username=email, full_name=v.full_name, password=v.password)
        user.save()
        v.delete()
    resp = Response(tokens_for(user), status=201)
    resp.set_cookie('uc_token', resp.data['access_token'],
                    max_age=7*86400, httponly=False, samesite='Lax', path='/')
    return resp


@api_view(['POST'])
def login(request):
    s = LoginSerializer(data=request.data)
    s.is_valid(raise_exception=True)
    user = s.validated_data['user']
    resp = Response(tokens_for(user))
    resp.set_cookie('uc_token', tokens_for(user)['access_token'],
                    max_age=7*86400, httponly=False, samesite='Lax', path='/')
    return resp


@api_view(['POST'])
def google_login(request):
    """
    Google One Tap / OAuth2 orqali kirish.
    Frontend Google ID tokenini yuboradi, biz tekshiramiz va JWT qaytaramiz.
    """
    credential = request.data.get('credential') or request.data.get('token')
    if not credential:
        return Response({'detail': 'Google token topilmadi'}, status=400)

    client_id = getattr(settings, 'GOOGLE_CLIENT_ID', '')
    if not client_id:
        return Response({'detail': 'GOOGLE_CLIENT_ID sozlanmagan'}, status=503)

    # Google tokenini tekshirish
    try:
        from google.oauth2 import id_token
        from google.auth.transport import requests as g_requests
        info = id_token.verify_oauth2_token(
            credential,
            g_requests.Request(),
            client_id,
            clock_skew_in_seconds=10,
        )
    except Exception as e:
        return Response({'detail': f'Google token xatosi: {e}'}, status=401)

    email     = info.get('email', '').lower()
    full_name = info.get('name') or email.split('@')[0]
    verified  = info.get('email_verified', False)

    if not email or not verified:
        return Response({'detail': 'Email tasdiqlanmagan'}, status=400)

    # Foydalanuvchini topish yoki yaratish
    user, created = User.objects.get_or_create(
        email__iexact=email,
        defaults={
            'email':     email,
            'full_name': full_name,
            'username':  email,
            'is_active': True,
        }
    )
    # Ism yangilash (agar avval yaratilgan bo'lsa va ismi bo'sh bo'lsa)
    if not created and not user.full_name:
        user.full_name = full_name
        user.save(update_fields=['full_name'])

    if not user.is_active:
        return Response({'detail': 'Hisobingiz bloklangan'}, status=403)

    if created:
        send_welcome_async(email, user.full_name)

    resp = Response({**tokens_for(user), 'created': created})
    resp.set_cookie('uc_token', tokens_for(user)['access_token'],
                    max_age=7*86400, httponly=False, samesite='Lax', path='/')
    return resp


@api_view(['POST'])
def logout_view(request):
    resp = Response({'ok': True})
    resp.delete_cookie('uc_token')
    return resp


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def me(request):
    if request.method == 'PATCH':
        name = (request.data.get('full_name') or '').strip()
        if not name or len(name) > 150:
            return Response({'detail': "Ism 1–150 belgi bo'lishi kerak"}, status=400)
        request.user.full_name = name
        request.user.save(update_fields=['full_name'])
    return Response(UserSerializer(request.user).data)
