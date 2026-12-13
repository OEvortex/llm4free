"""
Base class for TTS providers with OpenAI-compatible functionality.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import Generator, Optional

from litprinter import ic

from llm4free import exceptions
from llm4free.AIbase import TTSProvider


class BaseTTSProvider(TTSProvider):
    """
    Base class for TTS providers with OpenAI-compatible functionality.

    This class implements common methods and follows OpenAI TTS API patterns
    for speech generation, streaming, and audio handling.
    """

    required_auth = False

    # Supported models (can be overridden by subclasses)
    SUPPORTED_MODELS = [
        "gpt-4o-mini-tts",  # Latest intelligent realtime model
        "tts-1",  # Lower latency model
        "tts-1-hd",  # Higher quality model
    ]

    # Supported voices (can be overridden by subclasses)
    SUPPORTED_VOICES = [
        "alloy",
        "ash",
        "ballad",
        "coral",
        "echo",
        "fable",
        "nova",
        "onyx",
        "sage",
        "shimmer",
    ]

    # Supported output formats
    SUPPORTED_FORMATS = [
        "mp3",  # Default format
        "opus",  # Internet streaming, low latency
        "aac",  # Digital audio compression
        "flac",  # Lossless compression
        "wav",  # Uncompressed, low latency
        "pcm",  # Raw samples, 24kHz 16-bit
    ]

    def __init__(self):
        """Initialize the base TTS provider."""
        self.temp_dir = tempfile.mkdtemp(prefix="llm4free_tts_")
        self.default_model = "gpt-4o-mini-tts"
        self.default_voice = "coral"
        self.default_format = "mp3"

    GRADIO_ENDPOINT: Optional[str] = None
    provider_label: str = "TTS"

    def _get_result(self, event_id: str, verbose: bool = False) -> str:
        """Poll a Gradio SSE endpoint until the generated audio URL arrives."""
        if self.GRADIO_ENDPOINT is None:
            raise NotImplementedError("Subclass must set GRADIO_ENDPOINT")

        response = self.session.get(
            f"{self.GRADIO_ENDPOINT}/{event_id}",
            headers={"Accept": "text/event-stream"},
            timeout=self.timeout,
            stream=True,
        )
        response.raise_for_status()

        audio_url = None
        for line in response.iter_lines():
            if not line:
                continue
            line_str = line.decode("utf-8") if isinstance(line, bytes) else line
            if not line_str.startswith("data:"):
                continue
            data_str = line_str[5:].strip()
            if not data_str or data_str == "[null]":
                continue
            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if isinstance(data, list) and data and isinstance(data[0], dict):
                file_data = data[0]
                audio_url = file_data.get("url")
                if not audio_url and "path" in file_data:
                    audio_url = f"{self.BASE_URL}/gradio_api/file={file_data['path']}"
                break

        if not audio_url:
            raise exceptions.FailedToGenerateResponseError(
                f"No audio URL found in {self.provider_label} response"
            )
        return audio_url

    def validate_model(self, model: str) -> str:
        """
        Validate and return the model name.

        Args:
            model (str): Model name to validate

        Returns:
            str: Validated model name

        Raises:
            ValueError: If model is not supported
        """
        # If provider doesn't support models, return the model as-is
        if self.SUPPORTED_MODELS is None:
            return model

        if model not in self.SUPPORTED_MODELS:
            raise ValueError(
                f"Model '{model}' not supported. Available models: {', '.join(self.SUPPORTED_MODELS)}"
            )
        return model

    def validate_voice(self, voice: str) -> str:
        """
        Validate and return the voice name.

        Args:
            voice (str): Voice name to validate

        Returns:
            str: Validated voice name

        Raises:
            ValueError: If voice is not supported
        """
        if voice not in self.SUPPORTED_VOICES:
            raise ValueError(
                f"Voice '{voice}' not supported. Available voices: {', '.join(self.SUPPORTED_VOICES)}"
            )
        return voice

    def validate_format(self, response_format: str) -> str:
        """
        Validate and return the response format.

        Args:
            response_format (str): Response format to validate

        Returns:
            str: Validated response format

        Raises:
            ValueError: If format is not supported
        """
        if response_format not in self.SUPPORTED_FORMATS:
            raise ValueError(
                f"Format '{response_format}' not supported. Available formats: {', '.join(self.SUPPORTED_FORMATS)}"
            )
        return response_format

    def save_audio(
        self, audio_file: str, destination: Optional[str] = None, verbose: bool = False
    ) -> str:
        """
        Save audio to a specific destination.

        Args:
            audio_file (str): Path to the source audio file
            destination (str, optional): Destination path. Defaults to current directory with timestamp.
            verbose (bool, optional): Whether to print debug information. Defaults to False.

        Returns:
            str: Path to the saved audio file

        Raises:
            FileNotFoundError: If the audio file doesn't exist
        """
        import shutil
        import time

        source_path = Path(audio_file)

        if not source_path.exists():
            raise FileNotFoundError(f"Audio file not found: {audio_file}")

        if destination is None:
            # Create a default destination with timestamp in current directory
            timestamp = int(time.time())
            destination = os.path.join(os.getcwd(), f"speech_{timestamp}{source_path.suffix}")

        # Ensure the destination directory exists
        os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)

        # Copy the file
        shutil.copy2(source_path, destination)

        if verbose:
            ic.configureOutput(prefix="DEBUG| ")
            ic(f"Audio saved to {destination}")

        return destination

    def create_speech(
        self,
        input_text: str,
        model: Optional[str] = None,
        voice: Optional[str] = None,
        response_format: Optional[str] = None,
        instructions: Optional[str] = None,
        verbose: bool = False,
    ) -> str:
        """
        Create speech from input text (OpenAI-compatible interface).

        Args:
            input_text (str): The text to convert to speech
            model (str, optional): The TTS model to use
            voice (str, optional): The voice to use
            response_format (str, optional): Audio format (mp3, opus, aac, flac, wav, pcm)
            instructions (str, optional): Voice instructions for controlling speech aspects
            verbose (bool, optional): Whether to print debug information

        Returns:
            str: Path to the generated audio file
        """
        # Use defaults if not provided
        model = model or self.default_model
        voice = voice or self.default_voice
        response_format = response_format or self.default_format

        # Validate parameters
        self.validate_model(model)
        self.validate_voice(voice)
        self.validate_format(response_format)

        # Call the provider-specific TTS implementation
        return self.tts(
            text=input_text,
            model=model,
            voice=voice,
            response_format=response_format,
            instructions=instructions,
            verbose=verbose,
        )

    def stream_audio(
        self,
        text: str,
        model: Optional[str] = None,
        voice: Optional[str] = None,
        response_format: Optional[str] = None,
        instructions: Optional[str] = None,
        chunk_size: int = 1024,
        verbose: bool = False,
    ) -> Generator[bytes, None, None]:
        """
        Stream audio in chunks with OpenAI-compatible parameters.

        Args:
            text (str): The text to convert to speech
            model (str, optional): The TTS model to use
            voice (str, optional): The voice to use
            response_format (str, optional): Audio format
            instructions (str, optional): Voice instructions
            chunk_size (int, optional): Size of audio chunks to yield. Defaults to 1024.
            verbose (bool, optional): Whether to print debug information. Defaults to False.

        Yields:
            Generator[bytes, None, None]: Audio data chunks
        """
        # Generate the audio file using create_speech
        audio_file = self.create_speech(
            input_text=text,
            model=model,
            voice=voice,
            response_format=response_format,
            instructions=instructions,
            verbose=verbose,
        )

        # Stream the file in chunks
        with open(audio_file, "rb") as f:
            while chunk := f.read(chunk_size):
                yield chunk

    def tts(self, text: str, voice: Optional[str] = None, verbose: bool = False, **kwargs) -> str:
        """
        Abstract method for text-to-speech conversion.
        Must be implemented by subclasses.

        Args:
            text (str): The text to convert to speech
            **kwargs: Additional provider-specific parameters

        Returns:
            str: Path to the generated audio file

        Raises:
            NotImplementedError: If not implemented by subclass
        """
        raise NotImplementedError("Subclasses must implement the tts method")
