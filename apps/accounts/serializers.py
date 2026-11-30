from rest_framework import serializers
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.exceptions import InvalidToken
from django.contrib.auth import authenticate
from .models import User

class UserSerializer(serializers.ModelSerializer):
    is_admin = serializers.SerializerMethodField()
    class Meta:
        model  = User
        fields = ['id','email','full_name','is_admin','is_superuser','is_active','date_joined']
    def get_is_admin(self, obj):
        return obj.is_staff or obj.is_superuser

class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=8)
    class Meta:
        model  = User
        fields = ['email','full_name','password']
    def validate_email(self, v):
        v = v.strip().lower()
        if User.objects.filter(email__iexact=v).exists():
            raise serializers.ValidationError("Bu email allaqachon ro'yxatdan o'tgan")
        return v
    def create(self, data):
        return User.objects.create_user(
            email=data['email'],
            full_name=data['full_name'], password=data['password']
        )

class LoginSerializer(serializers.Serializer):
    email    = serializers.EmailField()
    password = serializers.CharField(write_only=True)
    def validate(self, data):
        user = authenticate(username=data['email'].strip().lower(), password=data['password'])
        if not user:
            raise serializers.ValidationError("Email yoki parol noto'g'ri")
        if not user.is_active:
            raise serializers.ValidationError("Hisobingiz bloklangan")
        data['user'] = user
        return data

def tokens_for(user):
    r = RefreshToken.for_user(user)
    r['tv'] = user.token_version
    return {'access_token': str(r.access_token), 'refresh': str(r), 'user': UserSerializer(user).data}


class VersionedTokenRefreshSerializer(TokenRefreshSerializer):
    """Bekor qilingan (eski token_version) refresh tokenlarni rad etadi"""
    def validate(self, attrs):
        from .authentication import token_is_current
        refresh = RefreshToken(attrs['refresh'])
        user = User.objects.filter(pk=refresh.get('user_id')).first()
        if not user or not user.is_active or not token_is_current(refresh, user):
            raise InvalidToken('Sessiya bekor qilingan, qaytadan kiring')
        return super().validate(attrs)
