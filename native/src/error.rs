use thiserror::Error;

/// Mirrors `api/exceptions.py` error hierarchy.
#[derive(Debug, Error)]
pub enum CxError {
    #[error("浏览器操作未获确认: {0}")]
    BrowserStudyStopped(String),

    #[error("登录失败: {0}")]
    LoginError(String),

    #[error("输入格式错误: {0}")]
    InputFormatError(String),

    #[error("超出最大回退次数: {0}")]
    MaxRollBackExceeded(String),

    #[error("超出最大重试次数: {0}")]
    MaxRetryExceeded(String),

    #[error("字体解码失败: {0}")]
    FontDecodeError(String),

    #[error("任务已取消")]
    TaskCancelled,

    #[error("配置错误: {0}")]
    ConfigError(String),

    #[error("凭据错误: {0}")]
    CredentialError(String),

    #[error("IO 错误: {0}")]
    Io(#[from] std::io::Error),
}

pub type CxResult<T> = Result<T, CxError>;
