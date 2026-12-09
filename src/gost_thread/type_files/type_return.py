from pydantic import BaseModel, Field


class TypeUtilsErrorReturn(BaseModel):
    """错误的返回结果"""
    status_code: int = Field(description="HTTP 状态码，例如 404、500")
    error: str = Field(description="简短的错误名称，例如 Not Found")
    detail: str = Field(description="具体的错误描述，便于客户端理解原因")
    code: str | None = Field(
        default=None,
        description="业务错误代码，例如 RESOURCE_NOT_FOUND"
    )
