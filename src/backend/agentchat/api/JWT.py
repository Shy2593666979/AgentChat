import os
import secrets
from pydantic.v1 import BaseSettings

_DEFAULT_SECRET_KEY = (
    os.environ.get("AUTHJWT_SECRET_KEY")
    or os.environ.get("JWT_SECRET_KEY")
    or secrets.token_urlsafe(32)
)


# 定义 Pydantic 的 BaseSettings 类
class Settings(BaseSettings):
    authjwt_secret_key: str = _DEFAULT_SECRET_KEY
    authjwt_token_location: list = ['cookies', 'headers']
    authjwt_cookie_csrf_protect: bool = False
