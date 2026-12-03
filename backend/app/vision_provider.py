"""OpenAI vision provider for Unspoken evidence extraction.

Bind acknowledged consent to provide the interface expected by ``extract_evidence()``:

    provider = OpenAIVisionProvider.from_env().bind_consent(consent_given=True)
    provider.analyse(asset_id: str, image_path: str) -> list[dict]

Each returned dict has ``{"text": str, "kind": "fact"}``.

Configuration
-------------
The provider is configured with an API key and model name. These should always
come from environment variables, never be hardcoded.

Environment variables (read by ``OpenAIVisionProvider.from_env()``):

    UNSPOKEN_VISION_API_KEY   — required; your OpenAI API key
    UNSPOKEN_VISION_MODEL     — optional; defaults to "gpt-4o-mini"
    UNSPOKEN_VISION_API_URL   — optional; defaults to the OpenAI chat completions
                                endpoint. Only that exact endpoint is trusted.
    UNSPOKEN_VISION_TIMEOUT   — optional; HTTP timeout in seconds, default 30

Consent requirement
-------------------
``OpenAIVisionProvider`` requires ``consent_given=True`` to be passed to
``analyse()``. If the flag is absent or False, the call raises
``ConsentRequiredError`` *before* any network activity. The caller (typically
the FastAPI ``Content_Analyzer`` layer) is responsible for confirming that the
user has acknowledged the AI processing disclosure before calling this provider.
For extract_evidence(), create a fresh binding with
``provider.bind_consent(consent_given=True)`` after that acknowledgement and pass
the returned provider to extraction. Do not cache bindings across sessions; discard
them if consent is withdrawn. Construction/from_env() never grants consent.

Transport is direct HTTPS with normal certificate validation, no redirects and
no environment/Windows proxy discovery. Alternate providers require a separate
deliberate integration, not an environment URL override.

Trust boundary
--------------
The prompt instructs the model to describe only visually observable content
and explicitly forbids assertions about internal emotional states. The response
parser enforces the same rules as ``evidence.py``:

- Empty text is rejected.
- ``kind="internal_emotion"`` is rejected (schema rule).
- The conservative emotion-assertion heuristic from ``evidence.py`` is applied
  (imported and reused, not duplicated).

Supported image formats: JPEG and PNG only.
Maximum image size accepted for encoding: 20 MiB (a conservative local limit).
Structural preflight checks headers, PNG chunk CRCs and basic JPEG framing;
it does not fully decode pixels or guarantee acceptance by the remote API.

Running a single manual integration test
-----------------------------------------
To verify the provider against the real API with one of the sample fixture
images (requires a valid API key and explicit intent):

    python -c "
    from backend.app.vision_provider import OpenAIVisionProvider
    import os

    provider = OpenAIVisionProvider.from_env()
    # Pass consent_given=True only after displaying the disclosure to the user
    # and receiving explicit acknowledgement.
    result = provider.analyse(
        asset_id='morning-view',
        image_path='backend/samples/media/morning view.png',
        consent_given=True,
    )
    for obs in result:
        print(obs)
    "

This command will make one real API call and incur a small charge.
Never run this in automated tests.
"""
import base64
import json
import os
import re
import ssl
import struct
import zlib
import http.client
import urllib.error
import urllib.request
from pathlib import Path

from backend.app.storyplan import StoryPlanError

# Re-use the same heuristic already validated in evidence.py.
from backend.app.evidence import _looks_like_emotion_assertion


# ---------------------------------------------------------------------------
# Public exception
# ---------------------------------------------------------------------------

class ConsentRequiredError(StoryPlanError):
    """Raised when analyse() is called without explicit consent_given=True.

    Inherits from StoryPlanError so it propagates through extract_evidence()
    as a trusted validation error rather than a generic exception.
    """


class VisionAPIError(StoryPlanError):
    """Safe transport failure: only locally defined category and HTTP status."""

    def __init__(self, category, status_code=None):
        self.category = category
        self.status_code = status_code
        status = f" HTTP {status_code}" if status_code is not None else ""
        detail = "; request timed out" if category == "timeout" else ""
        super().__init__(f"Vision API request failed:{status} ({category}){detail}")


class ConsentBoundVisionProvider:
    """Two-argument extraction interface, scoped to an acknowledged operation."""

    def __init__(self, provider, *, consent_given=False):
        if consent_given is not True:
            raise ConsentRequiredError("Explicit consent_given=True is required before binding")
        self._provider = provider

    def analyse(self, asset_id, image_path):
        return self._provider.analyse(asset_id, image_path, consent_given=True)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_MODEL = "gpt-4o-mini"
_DEFAULT_API_URL = "https://api.openai.com/v1/chat/completions"
_DEFAULT_TIMEOUT = 30  # seconds
_MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MiB local pre-flight limit
_MAX_RESPONSE_BYTES = 1024 * 1024

_SUPPORTED_MIME = {
    ".jpg":  "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png":  "image/png",
}


def _require_consent(asset_id, consent_given):
    if consent_given is not True:
        raise ConsentRequiredError(
            f"Asset {asset_id!r}: consent_given must be True before sending "
            f"user media to an external AI provider. Display the AI processing "
            f"disclosure and obtain explicit user acknowledgement first."
        )


def _validate_endpoint(url):
    # Exact matching avoids userinfo, lookalike hosts, ports, queries, fragments,
    # parser ambiguities and accidental non-OpenAI image/key transmission.
    if not isinstance(url, str) or url != _DEFAULT_API_URL:
        raise ValueError("Only the official OpenAI HTTPS chat completions endpoint is trusted")


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib raises HTTPError; never forward data or credentials.


def _open_request(req, *, timeout, context):
    _validate_endpoint(req.full_url)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _RejectRedirects(),
        urllib.request.HTTPSHandler(context=context),
    )
    return opener.open(req, timeout=timeout)


def _validate_image(raw, suffix):
    """Bounded structural preflight, not a full image decoder/security scanner."""
    invalid = StoryPlanError("Invalid or empty JPEG/PNG image; failed structural preflight")
    if suffix == ".png":
        if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise invalid
        offset, header, data_seen = 8, False, False
        while offset + 12 <= len(raw):
            size = int.from_bytes(raw[offset:offset+4], "big")
            kind = raw[offset+4:offset+8]
            end = offset + 12 + size
            if end > len(raw):
                raise invalid
            data = raw[offset+8:end-4]
            if zlib.crc32(kind + data) != int.from_bytes(raw[end-4:end], "big"):
                raise invalid
            if not header:
                if kind != b"IHDR" or size != 13:
                    raise invalid
                width, height, depth, colour, compression, filtering, interlace = struct.unpack(
                    ">IIBBBBB", data)
                depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8),
                          4: (8, 16), 6: (8, 16)}
                if (not width or not height or depth not in depths.get(colour, ())
                        or compression or filtering or interlace not in (0, 1)):
                    raise invalid
                header = True
            elif kind == b"IHDR":
                raise invalid
            if kind == b"IDAT" and size:
                data_seen = True
            if kind == b"IEND":
                if size != 0 or not data_seen or end != len(raw):
                    raise invalid
                return
            offset = end
        raise invalid
    # Walk JPEG segment lengths rather than accepting SOI/EOI alone. Require
    # a real frame header with dimensions and a nonempty entropy-coded scan.
    if not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9"):
        raise invalid
    offset, frame = 2, False
    while offset + 4 <= len(raw):
        if raw[offset] != 0xff:
            raise invalid
        while offset < len(raw) and raw[offset] == 0xff:
            offset += 1
        if offset >= len(raw):
            raise invalid
        marker = raw[offset]
        offset += 1
        if marker in (0, 0xd8, 0xd9) or 0xd0 <= marker <= 0xd7:
            raise invalid
        size = int.from_bytes(raw[offset:offset+2], "big")
        end = offset + size
        if size < 2 or end > len(raw) - 2:
            raise invalid
        segment = raw[offset+2:end]
        if marker in (0xc0, 0xc1, 0xc2):
            if (len(segment) < 6 or not int.from_bytes(segment[1:3], "big")
                    or not int.from_bytes(segment[3:5], "big")
                    or segment[5] not in (1, 3, 4) or len(segment) != 6 + 3 * segment[5]):
                raise invalid
            frame = True
        if marker == 0xda:
            if (not frame or len(segment) < 6 or segment[0] not in (1, 2, 3, 4)
                    or len(segment) != 4 + 2 * segment[0] or end >= len(raw) - 2):
                raise invalid
            return
        offset = end
    raise invalid

# The system prompt instructs the model to describe only observable content
# and explicitly forbids emotional or personal inferences.
_SYSTEM_PROMPT = (
    "You are a visual observation assistant. "
    "Describe only what is directly visible in the image: "
    "objects, settings, actions, lighting, composition, and colours. "
    "Do NOT infer, assert, or speculate about any person's internal emotional state, "
    "intentions, relationships, personal history, or life events. "
    "Do NOT use first-person language. "
    "Return a JSON object with a single key 'observations' whose value is an array "
    "of short factual strings. Each string must describe one observable detail. "
    "Respond with valid JSON only, no markdown fences."
)


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------

class OpenAIVisionProvider:
    """Vision provider pinned to the official OpenAI chat completions endpoint.

    Parameters
    ----------
    api_key:
        API key. Must not be empty. Never hardcoded — pass via from_env() or
        an explicit secret-management layer.
    model:
        Model identifier, e.g. ``"gpt-4o-mini"``.
    api_url:
        Must equal the official HTTPS endpoint; custom endpoints are rejected.
    timeout:
        HTTP timeout in seconds.
    """

    def __init__(self, api_key, model=_DEFAULT_MODEL,
                 api_url=_DEFAULT_API_URL, timeout=_DEFAULT_TIMEOUT):
        if not isinstance(api_key, str) or not api_key.strip() or any(ord(c) < 33 or ord(c) > 126 for c in api_key):
            raise ValueError("api_key must be a non-empty string")
        _validate_endpoint(api_url)
        self._api_key = api_key
        self._model = model
        self._api_url = api_url
        self._timeout = int(timeout)
        if isinstance(timeout, bool) or not 1 <= self._timeout <= 120:
            raise ValueError("timeout must be between 1 and 120 seconds")

    @classmethod
    def from_env(cls):
        """Construct from environment variables.

        Reads:
            UNSPOKEN_VISION_API_KEY  (required)
            UNSPOKEN_VISION_MODEL    (optional, default gpt-4o-mini)
            UNSPOKEN_VISION_API_URL  (optional)
            UNSPOKEN_VISION_TIMEOUT  (optional, seconds)

        Raises ValueError if UNSPOKEN_VISION_API_KEY is unset or empty.
        """
        api_key = os.environ.get("UNSPOKEN_VISION_API_KEY", "").strip()
        if not api_key:
            raise ValueError(
                "UNSPOKEN_VISION_API_KEY environment variable is not set. "
                "Set it before constructing OpenAIVisionProvider."
            )
        model   = os.environ.get("UNSPOKEN_VISION_MODEL", _DEFAULT_MODEL).strip() or _DEFAULT_MODEL
        api_url = os.environ.get("UNSPOKEN_VISION_API_URL", _DEFAULT_API_URL).strip() or _DEFAULT_API_URL
        timeout = os.environ.get("UNSPOKEN_VISION_TIMEOUT", str(_DEFAULT_TIMEOUT)).strip()
        try:
            timeout = int(timeout)
        except ValueError:
            timeout = _DEFAULT_TIMEOUT
        return cls(api_key=api_key, model=model, api_url=api_url, timeout=timeout)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def bind_consent(self, *, consent_given=False):
        """Bind explicit acknowledgement for one extraction/session operation."""
        return ConsentBoundVisionProvider(self, consent_given=consent_given)

    def analyse(self, asset_id, image_path, *, consent_given=False):
        """Analyse a local image file and return visual observations.

        Parameters
        ----------
        asset_id:
            Opaque ID used only in error messages.
        image_path:
            Absolute path to the image file (already resolved and validated
            by ``extract_evidence()``'s path-safety checks before this call).
        consent_given:
            Must be ``True``. If False or absent, raises ``ConsentRequiredError``
            *before* reading the image or making any network call.

        Returns
        -------
        list[dict]
            Each dict: ``{"text": str, "kind": "fact"}``.

        Raises
        ------
        ConsentRequiredError
            If ``consent_given`` is not True.
        StoryPlanError
            On unsupported image type, oversized image, API failure, timeout,
            malformed response, or a response that asserts internal emotions.
        """
        _require_consent(asset_id, consent_given)

        _validate_endpoint(self._api_url)

        path = Path(image_path)
        suffix = path.suffix.lower()
        mime = _SUPPORTED_MIME.get(suffix)
        if mime is None:
            raise StoryPlanError(
                f"Asset {asset_id!r}: unsupported image type {suffix!r}. "
                f"Supported types: {', '.join(_SUPPORTED_MIME)}"
            )

        try:
            with path.open("rb") as image:
                raw = image.read(_MAX_IMAGE_BYTES + 1)
        except OSError:
            raise StoryPlanError(
                f"Asset {asset_id!r}: cannot read image file"
            ) from None

        if len(raw) > _MAX_IMAGE_BYTES:
            raise StoryPlanError(
                f"Asset {asset_id!r}: image exceeds the {_MAX_IMAGE_BYTES // (1024*1024)} MiB "
                f"pre-flight size limit ({len(raw) // (1024*1024)} MiB actual)"
            )

        req = self._build_request(asset_id, raw, mime, suffix, consent_given=True)

        raw_response = self._http_call(req, asset_id)
        return self._parse_response(raw_response, asset_id)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_request(self, asset_id, raw, mime, suffix, *, consent_given=False):
        """Build the complete request in memory.

        No network and no file access. Re-checks consent and endpoint, runs the
        structural image preflight, and returns the urllib Request.
        """
        _require_consent(asset_id, consent_given)
        _validate_endpoint(self._api_url)
        _validate_image(raw, suffix)

        b64 = base64.b64encode(raw).decode("ascii")
        data_url = f"data:{mime};base64,{b64}"

        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": data_url, "detail": "low"},
                        },
                        {
                            "type": "text",
                            "text": (
                                "List the visually observable details in this image. "
                                "Return valid JSON only: "
                                '{\"observations\": [\"detail 1\", \"detail 2\", ...]}'
                            ),
                        },
                    ],
                },
            ],
            "max_tokens": 512,
            "temperature": 0,
        }

        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self._api_url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
                "User-Agent": "Unspoken/0.1",
            },
        )
        return req

    def _send(self, req, *, on_transport_start=None):
        """Transport only. Return ``(status, body_bytes)`` for a 2xx response.

        ``status`` is ``resp.status`` when it is an int, otherwise None.
        ``on_transport_start`` is called with no arguments immediately before
        ``_open_request``; an exception it raises propagates unchanged.
        """
        _validate_endpoint(req.full_url)
        ctx = ssl.create_default_context()
        if on_transport_start is not None:
            on_transport_start()
        try:
            with _open_request(req, timeout=self._timeout, context=ctx) as resp:
                body = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise VisionAPIError("response_too_large")
                status = getattr(resp, "status", None)
                return (status if type(status) is int else None), body
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()  # Never read or log an API error body.
            category = {400: "invalid_request", 401: "authentication", 403: "permission",
                        404: "not_found", 408: "timeout", 413: "request_too_large",
                        429: "rate_limit"}.get(status, "http_error")
            if 300 <= status < 400:
                category = "redirect_blocked"
            elif status >= 500:
                category = "server_error"
            raise VisionAPIError(category, status) from None
        except urllib.error.URLError as exc:
            category = "timeout" if isinstance(exc.reason, TimeoutError) else "network"
            raise VisionAPIError(category) from None
        except TimeoutError:
            raise VisionAPIError("timeout") from None
        except ssl.SSLError:
            raise VisionAPIError("tls") from None
        except (OSError, http.client.HTTPException):
            raise VisionAPIError("network") from None

    def _http_call(self, req, asset_id):
        """Execute the HTTP request, return the response body as str."""
        _, body = self._send(req)
        try:
            return body.decode("utf-8")
        except UnicodeError:
            raise VisionAPIError("invalid_response_encoding") from None

    def _parse_response(self, raw, asset_id):
        """Parse the chat completions response into list[dict]."""
        try:
            outer = json.loads(raw)
        except json.JSONDecodeError:
            raise StoryPlanError(
                f"Asset {asset_id!r}: vision API returned non-JSON response"
            ) from None

        # Extract the assistant message content.
        try:
            content = outer["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise StoryPlanError(
                f"Asset {asset_id!r}: unexpected vision API response structure"
            ) from None

        if not isinstance(content, str) or not content.strip():
            raise StoryPlanError(
                f"Asset {asset_id!r}: vision API returned empty message content"
            )

        # The model should return JSON. Strip markdown fences defensively.
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.DOTALL)

        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            raise StoryPlanError(
                f"Asset {asset_id!r}: vision model did not return valid JSON in "
                "message content"
            ) from None

        if not isinstance(parsed, dict) or "observations" not in parsed:
            raise StoryPlanError(
                f"Asset {asset_id!r}: vision model response missing 'observations' key"
            )

        observations = parsed["observations"]
        if not isinstance(observations, list):
            raise StoryPlanError(
                f"Asset {asset_id!r}: 'observations' must be a list, "
                f"got {type(observations).__name__}"
            )

        result = []
        for index, item in enumerate(observations):
            if not isinstance(item, str):
                raise StoryPlanError(
                    f"Asset {asset_id!r}: observation {index} is not a string "
                    f"(got {type(item).__name__})"
                )
            text = item.strip()
            if not text:
                raise StoryPlanError(
                    f"Asset {asset_id!r}: observation {index} is empty after stripping"
                )
            # Apply the same trust-boundary checks as extract_evidence().
            if _looks_like_emotion_assertion(text):
                raise StoryPlanError(
                    f"Asset {asset_id!r}: vision model observation {index} appears to "
                    f"assert an internal emotional state. Visual evidence must describe "
                    f"only observable content. (Conservative heuristic — not a semantic "
                    "guarantee.)"
                )
            result.append({"text": text, "kind": "fact"})

        return result
