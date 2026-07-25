from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    high_value_threshold: float = Field(10_000, alias="HIGH_VALUE_THRESHOLD")
    llm_mode: str = Field("mock", alias="LLM_MODE")

settings = Settings()
print("Threshold: ", settings.high_value_threshold, " | Mode: ", settings.llm_mode)