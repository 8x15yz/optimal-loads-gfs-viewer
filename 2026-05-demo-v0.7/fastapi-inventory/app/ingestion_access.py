"""Dedicated operator login. Keep the read-only monitoring account separate."""

import os
import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

basic = HTTPBasic(auto_error=False)


def operator(
    request: Request,
    response: Response,
    credentials: Annotated[HTTPBasicCredentials | None, Depends(basic)],
) -> str:
    user = os.getenv("INGESTION_USERNAME", "")
    password = os.getenv("INGESTION_PASSWORD", "")
    if not user or not password:
        raise HTTPException(503, "Ingestion operator login is not configured")
    user_ok = secrets.compare_digest(
        (credentials.username if credentials else "").encode(), user.encode()
    )
    pass_ok = secrets.compare_digest(
        (credentials.password if credentials else "").encode(), password.encode()
    )
    if not (user_ok and pass_ok):
        raise HTTPException(
            401,
            "Ingestion login required",
            headers={"WWW-Authenticate": 'Basic realm="Weather ingestion"'},
        )
    expected = (os.getenv("INGESTION_ORIGIN") or str(request.base_url)).rstrip("/")
    origin = request.headers.get("origin")
    if (origin is not None and origin != expected) or request.headers.get("sec-fetch-site") in (
        "cross-site",
        "same-site",
    ):
        raise HTTPException(403, "Same origin required")
    if request.method == "POST" and not origin and request.headers.get("x-ingestion-action") != "1":
        raise HTTPException(403, "Missing origin or action header")
    response.headers["Cache-Control"] = "no-store"
    return user
