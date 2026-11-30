from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.db.models.functions import Lower


class UserManager(BaseUserManager):
    def create_user(self, email, full_name='', password=None, **extra):
        if not email:
            raise ValueError('Email majburiy')
        email = self.normalize_email(email).strip().lower()
        user = self.model(email=email, username=email, full_name=full_name, **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, full_name='', password=None, **extra):
        extra.setdefault('is_staff', True)
        extra.setdefault('is_superuser', True)
        extra.setdefault('is_active', True)
        return self.create_user(email, full_name=full_name, password=password, **extra)


class User(AbstractUser):
    email     = models.EmailField(unique=True)
    full_name = models.CharField(max_length=150)
    username  = models.CharField(max_length=150, blank=True, default='')
    # Oshirilsa — foydalanuvchining barcha eski tokenlari bekor bo'ladi (majburiy logout)
    token_version = models.PositiveIntegerField(default=0)

    objects = UserManager()

    USERNAME_FIELD  = 'email'
    REQUIRED_FIELDS = ['full_name']

    class Meta:
        verbose_name        = 'Foydalanuvchi'
        verbose_name_plural = 'Foydalanuvchilar'
        ordering            = ['-date_joined']
        constraints         = [
            # Bir email katta/kichik harf bilan ikki marta ro'yxatdan o'tmasin
            models.UniqueConstraint(Lower('email'), name='accounts_user_email_ci_unique',
                                    violation_error_message="Bu email allaqachon ro'yxatdan o'tgan"),
        ]

    def __str__(self):
        return f'{self.full_name} <{self.email}>'

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        if not self.username:
            self.username = self.email
        super().save(*args, **kwargs)


class EmailVerification(models.Model):
    """Ro'yxatdan o'tishda emailga yuborilgan tasdiqlash kodi"""
    email      = models.EmailField(unique=True)
    full_name  = models.CharField(max_length=150)
    password   = models.CharField(max_length=128)   # allaqachon hash qilingan
    code_hash  = models.CharField(max_length=128)
    attempts   = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = 'Email tasdiqlash'
        verbose_name_plural = 'Email tasdiqlashlar'

    def __str__(self):
        return self.email
