import os
from dotenv import load_dotenv

# Locally, a .env file exists next to the app and is loaded so os.environ is
# populated the same way it would be by ECS secret/parameter injection.
# In ECS the image never ships a .env file, so this is a no-op and the
# variables ECS injected into the container environment pass straight through.
_ENV_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
if os.path.exists(_ENV_FILE):
    load_dotenv(_ENV_FILE)


class Settings:
    APP_NAME: str = os.environ.get("APP_NAME", "fastapi-demo")
    APP_ENV: str = os.environ.get("APP_ENV", "local")

    DB_HOST: str = os.environ.get("DB_HOST", "localhost")
    DB_PORT: str = os.environ.get("DB_PORT", "3306")
    DB_NAME: str = os.environ.get("DB_NAME", "demo")
    DB_USER: str = os.environ.get("DB_USER", "demo")
    DB_PASSWORD: str = os.environ.get("DB_PASSWORD", "")

    @property
    def database_url(self) -> str:
        return (
            f"mysql+pymysql://{self.DB_USER}:{self.DB_PASSWORD}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
        )


settings = Settings()
