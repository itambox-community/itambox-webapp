import ipaddress
import os
import re
import socket
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _


def _is_globally_routable(ip):
    """True only for a publicly routable address.

    Rejects everything that is not global instead of enumerating dangerous
    ranges, so shared address space (100.64.0.0/10, e.g. Alibaba metadata at
    100.100.100.200) and ranges nobody listed are refused too. An IPv4-mapped
    IPv6 address is judged by its embedded IPv4 address, since the
    classification of ::ffff:0:0/96 differs between Python versions.
    """
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global and not ip.is_multicast


def _parse_url_parts(url):
    """Split an outbound URL, converting parser failures to form validation errors."""
    try:
        return urlsplit(url)
    except ValueError:
        raise ValidationError(_("URL is not a valid URL.")) from None


def _url_host_and_port(parts):
    """Read a split URL's host and port, rejecting unparsable/out-of-range ports."""
    try:
        return parts.hostname, parts.port
    except ValueError:
        raise ValidationError(_("URL is not a valid URL.")) from None


def validate_external_url(url, allow_private=False):
    """
    SSRF guard for user/tenant-configured outbound URLs (webhooks, notification
    channels). Rejects non-HTTP(S) schemes and any URL whose host resolves to a
    address that is not globally routable (loopback, link-local incl. cloud
    metadata 169.254.169.254, private, CGNAT shared space, reserved, multicast,
    unspecified).

    Resolution is performed here and the caller should connect to the validated
    address; re-validate at send time to limit DNS-rebinding exposure.
    Returns the list of resolved ip_address objects on success.
    """
    if not url:
        raise ValidationError(_("A URL is required."))

    parts = _parse_url_parts(url)
    if parts.scheme not in ("http", "https"):
        raise ValidationError(_("URL scheme must be http or https."))
    host, port = _url_host_and_port(parts)
    if not host:
        raise ValidationError(_("URL has no host."))

    # A bare IP literal is checked directly even if DNS is unavailable.
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        infos = [(None, None, None, None, (str(literal_ip), 0))]
    else:
        # Resolve every address the host maps to and reject if ANY is internal.
        try:
            infos = socket.getaddrinfo(host, port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            # FAIL CLOSED. An unresolvable host cannot be pinned to a validated
            # address, and "allow it through" would let an attacker-controlled
            # resolver answer differently at send time (DNS rebinding: benign at
            # validation, 169.254.169.254 at connect). A transient DNS outage
            # making a webhook save/send fail is the acceptable cost.
            raise ValidationError(_("URL host could not be resolved; refusing to accept it unverified.")) from None

    resolved = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        resolved.append(ip)
        if allow_private:
            continue
        if not _is_globally_routable(ip):
            raise ValidationError(_("URL host resolves to a disallowed internal address (%(ip)s).") % {"ip": str(ip)})
    return resolved


def saml_metadata_source_has_content(value):
    """Whether one SAML metadata source value declares actual content.

    Empty strings, empty lists and empty mappings mean "no source of this
    kind" (the runtime fallback itself uses ``{"local": []}``), so they never
    count as content.
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(saml_metadata_source_has_content(item) for item in value)
    if isinstance(value, dict):
        return any(saml_metadata_source_has_content(item) for item in value.values())
    return bool(value)


#: The only metadata keys a UI-/database-managed SAML entry may carry:
#: ``inline`` XML plus the ITAMbox-only ``idp_entity_id`` hint (read by our own
#: duplicate-IdP checks, never handed to pysaml2). Any other source key —
#: ``local`` paths, ``remote`` URLs, ``mdq``/``mdfile``/``loader`` or keys
#: future pysaml2 versions may add — would make pysaml2 read arbitrary server
#: files, perform unpinned outbound fetches (SSRF) or import arbitrary classes.
UI_SAML_METADATA_ALLOWED_KEYS = frozenset({"inline", "idp_entity_id", "idp_entityid"})


def ui_saml_metadata_forbidden_sources(metadata):
    """Return the non-allowlisted metadata keys carried with content.

    UI-/database-managed SAML entries hand their metadata to pysaml2 at login
    time, so only :data:`UI_SAML_METADATA_ALLOWED_KEYS` are accepted: any other
    source key with content would make pysaml2 read arbitrary server files
    (``local``/``mdfile``), perform unpinned outbound fetches (``remote``/
    ``mdq``, SSRF) or import arbitrary classes (``loader``/list specs).
    Empty values declare no source of that kind and never count as content.
    Environment-managed entries are operator-controlled and exempt from this
    rule; this helper only ever runs against database/UI payloads. The returned
    key names are safe to show; the source values themselves (paths, URLs) are
    never echoed. Non-dict payloads are reported by
    :func:`ui_saml_metadata_refused` instead.
    """
    if not isinstance(metadata, dict):
        return ()
    return tuple(
        key
        for key in metadata
        if key not in UI_SAML_METADATA_ALLOWED_KEYS and saml_metadata_source_has_content(metadata[key])
    )


def ui_saml_metadata_inline_is_text(value):
    """Whether an ``inline`` metadata value is an XML string or a list of XML strings.

    Nested mappings or other objects inside ``inline`` are refused: they are
    not metadata documents and must never reach a pysaml2 metadata store.
    """
    if isinstance(value, str):
        return True
    if isinstance(value, (list, tuple)):
        return all(isinstance(item, str) for item in value)
    return False


def ui_saml_metadata_refused(metadata):
    """Whether a UI-/database-managed SAML metadata payload must be refused.

    True when the payload is present but not a JSON object (e.g. a pysaml2
    list spec, which ``MetadataStore.imp`` would resolve through
    ``importlib``), or when its ``inline`` value is not text. Non-allowlisted
    keys with content are reported by :func:`ui_saml_metadata_forbidden_sources`
    and also make this True. An absent/``None`` payload declares no metadata
    and is not refused here (callers requiring inline XML check that
    separately); the runtime loader never hands a database payload to pysaml2
    raw in any case.
    """
    if metadata is None:
        return False
    if not isinstance(metadata, dict):
        return True
    if ui_saml_metadata_forbidden_sources(metadata):
        return True
    return "inline" in metadata and not ui_saml_metadata_inline_is_text(metadata["inline"])


class CustomValidator:
    def validate(self, instance, request=None):
        raise NotImplementedError

    @classmethod
    def validate_object(cls, instance):

        model_path = f"{instance._meta.app_label}.{instance._meta.model_name}"
        rules = getattr(settings, "CUSTOM_VALIDATORS", {}).get(model_path, {})
        if rules:
            parse_json_rules(instance, rules)


def _json_length_error(field_name, value, field_rules):
    error = None
    if "min_length" in field_rules and isinstance(value, str):
        min_length = field_rules["min_length"]
        if len(value) < min_length:
            error = ValidationError(
                _("%(field)s must be at least %(min)d characters."),
                params={"field": field_name, "min": min_length},
            )

    if "max_length" in field_rules and isinstance(value, str):
        max_length = field_rules["max_length"]
        if len(value) > max_length:
            error = ValidationError(
                _("%(field)s must be at most %(max)d characters."),
                params={"field": field_name, "max": max_length},
            )
    return error


def _json_numeric_error(field_name, value, field_rules):
    error = None
    if "min" in field_rules and isinstance(value, (int, float)):
        min_val = field_rules["min"]
        if value < min_val:
            error = ValidationError(
                _("%(field)s must be at least %(min)s."),
                params={"field": field_name, "min": min_val},
            )

    if "max" in field_rules and isinstance(value, (int, float)):
        max_val = field_rules["max"]
        if value > max_val:
            error = ValidationError(
                _("%(field)s must be at most %(max)s."),
                params={"field": field_name, "max": max_val},
            )
    return error


def _json_pattern_error(field_name, value, field_rules):
    if "pattern" not in field_rules or not isinstance(value, str):
        return None
    try:
        if not re.match(field_rules["pattern"], value):
            return ValidationError(
                _("%(field)s does not match required pattern."),
                params={"field": field_name},
            )
    except re.error:
        # A malformed schema pattern is a definition problem, not bad user input.
        return None
    return None


def _validate_json_field(field_name, value, field_rules):
    if field_rules.get("required", False) and not value:
        return ValidationError(
            _("%(field)s is required."),
            params={"field": field_name},
        )
    if value is None or value == "":
        return None

    error = None
    for validator in (_json_length_error, _json_numeric_error, _json_pattern_error):
        field_error = validator(field_name, value, field_rules)
        if field_error is not None:
            error = field_error
    return error


def parse_json_rules(instance, rules):
    errors = {}
    for field_name, field_rules in rules.items():
        if field_name == "__all__":
            continue
        error = _validate_json_field(field_name, getattr(instance, field_name, None), field_rules)
        if error is not None:
            errors[field_name] = error

    if errors:
        raise ValidationError(errors)


def validate_file_attachment(file):
    # 1. Size Validation (10 MB limit)
    max_size = 10 * 1024 * 1024
    if file.size > max_size:
        raise ValidationError(_("File size must not exceed 10 MB."))

    # 2. Extension Validation (blacklist dangerous extensions). Kept broad because the
    # libmagic signature check below is best-effort (it degrades to '' when python-magic /
    # libmagic is unavailable in the running image), so the extension gate must stand alone.
    ext = os.path.splitext(file.name)[1].lower()
    dangerous_extensions = {
        ".exe",
        ".dll",
        ".bat",
        ".cmd",
        ".sh",
        ".bash",
        ".php",
        ".phtml",
        ".pl",
        ".py",
        ".cgi",
        ".asp",
        ".aspx",
        ".jsp",
        ".vbs",
        ".vbe",
        ".scr",
        ".pif",
        ".app",
        ".msi",
        ".com",
        ".htm",
        ".html",
        ".xhtml",
        ".shtml",
        ".xml",
        ".svg",
        ".svgz",
        ".mhtml",
        ".mht",
        ".jar",
        ".iso",
        ".jnlp",
        ".hta",
        ".js",
        ".jse",
        ".wsf",
        ".ps1",
        ".psm1",
        ".reg",
    }
    if ext in dangerous_extensions:
        raise ValidationError(
            _("Files with extension '%(ext)s' are not allowed for security reasons."), params={"ext": ext}
        )

    # 3. Magic Mime Validation (blacklist dangerous mime types)
    try:
        initial_pos = file.tell()
        file.seek(0)
        chunk = file.read(2048)
        file.seek(initial_pos)
        # inline import: optional-dependency: python-magic is excluded on native
        # Windows; the except branch is the documented fallback.
        import magic

        mime_type = magic.from_buffer(chunk, mime=True).lower()
    # broad except: availability-tradeoff: a missing libmagic or unreadable upload leaves the
    # signature unknown; the extension blocklist above still refuses dangerous files
    except Exception:
        # libmagic unavailable: do NOT fall back to the client-supplied
        # Content-Type (attacker-controlled, defeats this check). The extension
        # blacklist above remains the gate; treat the signature as unknown.
        mime_type = ""

    dangerous_mimes = {
        "application/x-dosexec",
        "application/x-msdownload",
        "text/html",
        "application/xml",
        "text/xml",
        "image/svg+xml",
        "application/x-executable",
        "application/x-sharedlib",
        "application/x-shellscript",
        "text/x-php",
        "application/x-httpd-php",
        "text/x-python",
        "text/x-script.python",
        "text/x-perl",
        "text/x-script.perl",
    }
    if mime_type in dangerous_mimes:
        raise ValidationError(_("Uploaded file signature is not allowed for security reasons."))


# The raster image signatures an attachment may carry. Shared by the upload
# validator and the inline image proxy: content whose signature is outside this
# set is never served inline.
SAFE_IMAGE_ATTACHMENT_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/bmp", "image/x-ms-bmp", "image/webp"}
)


def detect_image_mime(file):
    """Return the MIME type detected in the file's own bytes, or "".

    Never trusts the client-supplied filename or Content-Type: it prefers a
    libmagic signature check and falls back to Pillow when libmagic is
    unavailable (native Windows, minimal runtime images). Callers compare the
    result against ``SAFE_IMAGE_ATTACHMENT_MIMES``: libmagic reports the real
    type of whatever it is handed, so a non-raster file comes back with its own
    MIME (``image/svg+xml`` for an SVG) rather than an empty string.
    """
    initial_pos = file.tell()
    file.seek(0)
    chunk = file.read(2048)
    file.seek(initial_pos)

    try:
        # inline import: optional-dependency: python-magic is excluded on native
        # Windows; the except branch is the documented Pillow fallback.
        import magic

        mime_type = magic.from_buffer(chunk, mime=True).lower()
    # broad except: boundary-isolation: python-magic fails with ImportError or its own
    # MagicException, which cannot be named when the package is absent
    except Exception:
        # libmagic unavailable: verify the bytes are a real image with Pillow
        # rather than trusting the client-supplied Content-Type (which an
        # attacker controls). Anything Pillow can't decode fails closed.
        try:
            # inline import: optional-dependency: Pillow is the documented
            # fallback when libmagic is unavailable.
            from PIL import Image

            file.seek(0)
            with Image.open(file) as img:
                img.verify()
                pil_format = (img.format or "").lower()
            file.seek(initial_pos)
            mime_type = {
                "png": "image/png",
                "jpeg": "image/jpeg",
                "gif": "image/gif",
                "bmp": "image/bmp",
                "webp": "image/webp",
            }.get(pil_format, "")
        # broad except: boundary-isolation: Pillow decoders raise many unrelated types on hostile
        # input; an undecodable file gets no MIME and is refused
        except Exception:
            file.seek(initial_pos)
            mime_type = ""
    return mime_type


def validate_image_attachment(file):
    # 1. Size Validation (5 MB limit)
    max_size = 5 * 1024 * 1024
    if file.size > max_size:
        raise ValidationError(_("Image size must not exceed 5 MB."))

    # 2. Extension Validation (whitelist safe image extensions)
    ext = os.path.splitext(file.name)[1].lower()
    allowed_extensions = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}
    if ext not in allowed_extensions:
        raise ValidationError(
            _("Image format '%(ext)s' is not supported. Please upload a PNG, JPG, JPEG, GIF, BMP, or WebP image."),
            params={"ext": ext},
        )

    # 3. Magic Mime Validation (verify actual file signature)
    mime_type = detect_image_mime(file)

    if mime_type not in SAFE_IMAGE_ATTACHMENT_MIMES:
        raise ValidationError(
            _("Uploaded file signature does not match a valid image format (PNG, JPG, GIF, BMP, WebP).")
        )
