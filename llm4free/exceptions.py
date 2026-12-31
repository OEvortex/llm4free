WATCH_URL = "https://www.youtube.com/watch?v={video_id}"


class LLM4FreeE(Exception):
    """
    Base exception class for all LLM4Free related errors.

    This class serves as the root for all custom exceptions raised by the LLM4Free library.
    It provides a common base for catching and handling errors specific to LLM4Free.
    """

    pass


class MissingRequirementsError(LLM4FreeE):
    """
    Exception raised when required dependencies are missing.

    This exception is raised when a feature requires certain libraries or packages that are not installed.
    It indicates that the user needs to install the missing dependencies to use the feature.
    """

    pass


class APIConnectionError(LLM4FreeE):
    """
    Exception raised when there are issues connecting to an API.

    This exception is raised when a network connection to an external API fails.
    It indicates a problem with the network or the API server itself.
    """

    pass


class AuthenticationError(LLM4FreeE):
    """
    Exception raised when authentication to a service fails.

    This exception is raised when the provided credentials are invalid or expired.
    It indicates that the application cannot authenticate with the service.
    """

    pass


class RatelimitE(LLM4FreeE):
    """
    Exception raised when an API rate limit is exceeded.

    This exception is raised when the number of requests to an API exceeds the allowed limit within a given time frame.
    It indicates that the application is making too many requests and needs to slow down.
    """

    pass


class TimeoutE(LLM4FreeE):
    """
    Exception raised when a request to an API times out.

    This exception is raised when a request to an API takes longer than the allowed time to complete.
    It indicates a problem with the network or the API server being slow to respond.
    """

    pass


class FailedToGenerateResponseError(LLM4FreeE):
    """
    Exception raised when a provider fails to generate a response.

    This exception is raised when a provider is unable to generate a response for a given request.
    It indicates an issue with the provider's logic or data.
    """

    pass


class ProviderConnectionError(LLM4FreeE):
    """
    Exception raised when there are issues connecting to a specific provider.
    """

    pass


class TranscriptRetrievalError(LLM4FreeE):
    """
    Base class for transcript retrieval errors.

    This class serves as the root for all custom exceptions related to transcript retrieval.
    It provides a common base for catching and handling errors specific to transcript retrieval.

    Args:
        video_id (str): The ID of the video for which the transcript retrieval failed.
        message (str): A message describing the error.
    """

    def __init__(self, video_id, message):
        super().__init__(message.format(video_url=WATCH_URL.format(video_id=video_id)))
        self.video_id = video_id


class YouTubeRequestFailedError(TranscriptRetrievalError):
    """
    Exception raised when a request to YouTube fails.

    This exception is raised when a network request to YouTube fails.
    It indicates a problem with the network or the YouTube server itself.

    Args:
        video_id (str): The ID of the video for which the request failed.
        http_error (str): The HTTP error that occurred.
    """

    def __init__(self, video_id, http_error):
        message = "Request to YouTube failed: {reason}"
        super().__init__(video_id, message.format(reason=str(http_error)))


class VideoUnavailableError(TranscriptRetrievalError):
    """
    Exception raised when the video is unavailable.

    This exception is raised when the requested video is no longer available on YouTube.
    It indicates that the video has been removed or made private.

    Args:
        video_id (str): The ID of the unavailable video.
    """

    def __init__(self, video_id):
        message = "The video is no longer available"
        super().__init__(video_id, message)


class InvalidVideoIdError(TranscriptRetrievalError):
    """
    Exception raised when an invalid video ID is provided.

    This exception is raised when the provided video ID is not in the correct format.
    It indicates that the application is using a URL instead of the video ID.

    Args:
        video_id (str): The invalid video ID.
    """

    def __init__(self, video_id):
        message = (
            "You provided an invalid video id. Make sure you are using the video id and NOT the url!\n\n"
            'Do NOT run: `YTTranscriber.get_transcript("https://www.youtube.com/watch?v=1234")`\n'
            'Instead run: `YTTranscriber.get_transcript("1234")`'
        )
        super().__init__(video_id, message)


class TooManyRequestsError(TranscriptRetrievalError):
    """
    Exception raised when YouTube rate limits the requests.

    This exception is raised when YouTube rate limits the requests from the current IP address.
    It indicates that the application is making too many requests and needs to slow down or use a different IP.

    Args:
        video_id (str): The ID of the video for which the request was rate-limited.
    """

    def __init__(self, video_id):
        message = (
            "YouTube is receiving too many requests from this IP and now requires solving a captcha to continue. "
            "One of the following things can be done to work around this:\n\
            - Manually solve the captcha in a browser and export the cookie. "
            "- Use a different IP address\n\
            - Wait until the ban on your IP has been lifted"
        )
        super().__init__(video_id, message)


class TranscriptsDisabledError(TranscriptRetrievalError):
    """
    Exception raised when transcripts are disabled for the video.

    This exception is raised when the video has subtitles disabled.
    It indicates that the application cannot retrieve transcripts for this video.

    Args:
        video_id (str): The ID of the video with disabled transcripts.
    """

    def __init__(self, video_id):
        message = "Subtitles are disabled for this video"
        super().__init__(video_id, message)


class NotTranslatableError(TranscriptRetrievalError):
    """
    Exception raised when the transcript is not translatable.

    This exception is raised when the requested language is not translatable.
    It indicates that the application cannot translate the transcript to the requested language.

    Args:
        video_id (str): The ID of the video with a non-translatable transcript.
    """

    def __init__(self, video_id):
        message = "The requested language is not translatable"
        super().__init__(video_id, message)


class TranslationLanguageNotAvailableError(TranscriptRetrievalError):
    """
    Exception raised when the requested translation language is not available.

    This exception is raised when the requested translation language is not supported for the transcript.
    It indicates that the application cannot translate the transcript to the requested language.

    Args:
        video_id (str): The ID of the video for which the translation language is not available.
    """

    def __init__(self, video_id):
        message = "The requested translation language is not available"
        super().__init__(video_id, message)


class CookiePathInvalidError(TranscriptRetrievalError):
    """
    Exception raised when the cookie path is invalid.

    This exception is raised when the provided cookie path is invalid.
    It indicates that the application cannot access the cookie file.

    Args:
        video_id (str): The ID of the video for which the cookie path is invalid.
    """

    def __init__(self, video_id):
        message = "The provided cookie path is invalid"
        super().__init__(video_id, message)


class FailedToCreateConsentCookieError(TranscriptRetrievalError):
    """
    Exception raised when consent cookie creation fails.

    This exception is raised when the application fails to automatically give consent to saving cookies.
    It indicates that the application cannot proceed without the consent cookie.

    Args:
        video_id (str): The ID of the video for which the consent cookie creation failed.
    """

    def __init__(self, video_id):
        message = "Failed to automatically give consent to saving cookies"
        super().__init__(video_id, message)


class NoTranscriptFoundError(TranscriptRetrievalError):
    """
    Exception raised when no transcript is found for the requested language codes.

    This exception is raised when no transcripts are found for any of the requested language codes.
    It indicates that the application cannot retrieve transcripts for the requested languages.

    Args:
        video_id (str): The ID of the video for which no transcript was found.
        requested_language_codes (list): The list of requested language codes.
        transcript_data (dict): The transcript data that was found.
    """

    def __init__(self, video_id, requested_language_codes, transcript_data):
        message = (
            "No transcripts were found for any of the requested language codes: {requested_language_codes}\n\n"
            "{transcript_data}"
        )
        super().__init__(
            video_id,
            message.format(
                requested_language_codes=requested_language_codes,
                transcript_data=str(transcript_data),
            ),
        )
