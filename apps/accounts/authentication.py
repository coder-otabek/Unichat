from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken


def token_is_current(token, user):
    """Token foydalanuvchining joriy token_version'iga mosmi"""
    return int(token.get('tv', 0)) == user.token_version


class VersionedJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if not token_is_current(validated_token, user):
            raise InvalidToken('Sessiya bekor qilingan, qaytadan kiring')
        return user
