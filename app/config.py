from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment or .env file."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "TallyFlow AI"
    database_url: str = "sqlite:///./tallyflow.db"
    tally_xml_url: str = "http://localhost:9000"
    tally_company_name: str = "Acme Traders Pvt Ltd"
    redis_url: str = "redis://localhost:6379/0"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    default_company_state_code: str = "27"


settings = Settings()
