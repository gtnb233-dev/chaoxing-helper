try:
    from requests.exceptions import JSONDecodeError
except ImportError:
    from json import JSONDecodeError


class BrowserStudyStopped(Exception):
    """浏览器操作未获确认，必须退出本轮调度，不能作为普通失败重试。"""


class LoginError(Exception):
    def __init__(self, *args: object):
        super().__init__(*args)


class InputFormatError(Exception):
    def __init__(self, *args: object):
        super().__init__(*args)


class MaxRollBackExceeded(Exception):
    def __init__(self, *args: object):
        super().__init__(*args)


class MaxRetryExceeded(Exception):
    def __init__(self, *args: object):
        super().__init__(*args)


class FontDecodeError(Exception):
    def __init__(self, *args: object):
        super().__init__(*args)
