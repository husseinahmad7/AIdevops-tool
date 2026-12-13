"""Bounded HTTP observations. Never return response bodies or asserted values."""

import hashlib
import http.client
import json
import math
import re
import socket
import ssl
import threading
import time

from .errors import OpsError, require
from .models import HttpCheck


def service_checks(spec, name):
    # The traditional readiness contract accepts any 2xx. Explicit checks are exact.
    return [(HttpCheck(path=spec.services[name].readiness_path), True)] + [
        (check, False) for check in spec.verification.get(name, [])
    ]


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON key")
        value[key] = item
    return value


def _pointer(value, pointer):
    for token in pointer.split("/")[1:] if pointer else []:
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            if not re.fullmatch(r"0|[1-9][0-9]*", token) or len(token) > 10:
                raise ValueError("Invalid array index")
            value = value[int(token)]
        elif isinstance(value, dict):
            value = value[token]
        else:
            raise ValueError("Pointer traverses a scalar")
    return value


def assert_response(check, status, headers, body, *, generation=None, readiness=False):
    """Failures disclose only the failed assertion category, including on bad JSON."""
    require(
        len(body) <= check.max_bytes, "http_body_limit", "HTTP response exceeds limit"
    )
    require(
        200 <= status < 300 if readiness else status == check.status,
        "http_status",
        "HTTP status assertion failed",
    )
    observed = {}
    for key, value in headers:
        observed.setdefault(key.lower(), []).append(value)
    for key, value in check.headers.items():
        require(
            observed.get(key.lower()) == [value],
            "http_header",
            "HTTP response header assertion failed",
        )
    if generation is not None:
        require(
            observed.get("x-aidevops-release") == [generation],
            "routing",
            "Routed generation assertion failed",
        )
    if check.body_sha256:
        require(
            hashlib.sha256(body).hexdigest() == check.body_sha256,
            "http_digest",
            "HTTP body checksum assertion failed",
        )
    if check.json_equals:
        try:
            value = json.loads(
                body,
                object_pairs_hook=_object,
                parse_constant=_invalid_json,
                parse_float=_finite_number,
            )
            for pointer, expected in check.json_equals.items():
                actual = _pointer(value, pointer)
                if type(actual) is not type(expected) or actual != expected:
                    raise ValueError("Scalar mismatch")
        except (ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
            raise OpsError("http_json", "HTTP JSON assertion failed") from exc


def _invalid_json(_):
    raise ValueError("Non-finite JSON")


def _finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON")
    return number


def probe(
    host,
    port,
    domain,
    check,
    *,
    tls=False,
    generation=None,
    readiness=False,
    deadline=None,
):
    # http.client does not use environment proxies or follow redirects. HTTPS keeps
    # normal CA/hostname validation and SNI; request targets can only be relative paths.
    deadline = min(float("inf") if deadline is None else deadline, time.monotonic() + 5)
    timeout = deadline - time.monotonic()
    require(timeout > 0, "http_deadline", "HTTP observation deadline expired")
    connection = (
        http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ssl.create_default_context()
        )
        if tls
        else http.client.HTTPConnection(host, port, timeout=timeout)
    )
    watchdog = None
    try:
        connection.connect()
        active_socket = connection.sock

        def interrupt_read():
            try:
                active_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        # Socket timeouts alone reset on each read: slow headers could otherwise
        # hold the host lock indefinitely. Shutdown also interrupts buffered reads.
        watchdog = threading.Timer(max(0, deadline - time.monotonic()), interrupt_read)
        watchdog.daemon = True
        watchdog.start()
        connection.request(
            "GET",
            check.path,
            headers={
                "Host": domain,
                "Accept-Encoding": "identity",
                "Cache-Control": "no-cache",
            },
        )
        response = connection.getresponse()
        # Bound total read duration as well as size, including a slow streaming peer.
        body = bytearray()
        while len(body) <= check.max_bytes and not response.isclosed():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HTTP read deadline")
            active_socket.settimeout(remaining)
            chunk = response.read1(min(65536, check.max_bytes + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
        require(
            time.monotonic() < deadline,
            "http_deadline",
            "HTTP observation deadline expired",
        )
        assert_response(
            check,
            response.status,
            response.getheaders(),
            bytes(body),
            generation=generation,
            readiness=readiness,
        )
        require(
            response.length in (None, 0),
            "http_body_incomplete",
            "HTTP response ended before its declared length",
        )
        return {
            "status": response.status,
            "assertions": ["status"]
            + (["release_header"] if generation is not None else [])
            + (["headers"] if check.headers else [])
            + (["json"] if check.json_equals else [])
            + (["body_sha256"] if check.body_sha256 else []),
        }
    except OpsError:
        raise
    except ssl.SSLCertVerificationError as exc:
        raise OpsError(
            "http_tls_certificate", "TLS certificate trust or hostname check failed"
        ) from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise OpsError(
            "http_unreachable", "HTTP observation could not be completed"
        ) from exc
    finally:
        if watchdog is not None:
            watchdog.cancel()
        connection.close()
