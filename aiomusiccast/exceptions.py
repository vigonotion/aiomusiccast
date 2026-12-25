class MusicCastException(Exception):
    pass


class MusicCastUnsupportedException(Exception):
    pass


class MusicCastGroupException(MusicCastException):
    pass


class MusicCastConnectionException(MusicCastException):
    pass


class MusicCastResponseException(MusicCastConnectionException):
    """A required read was answered with an error response_code."""


class MusicCastConfigurationException(MusicCastGroupException):
    pass


class MusicCastParamException(MusicCastException):
    pass
