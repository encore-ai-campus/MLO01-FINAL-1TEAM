"""Loopback-only PIPE fixture. Test identity and deterministic embeddings."""
from datetime import UTC, datetime
import os
from uuid import UUID

from fastapi import Request

from rag_pipeline.main import create_app
from rag_shared.auth_context import AuthContext, get_auth_context

app = create_app()


async def fixture_actor():
    return AuthContext(principal_type="user", user_id=UUID(int=8202), status="ACTIVE",
                       role="DEPT_MANAGER", dept_code="FIN", active_pack="it_service",
                       snapshot_at=datetime.now(UTC))


if not os.environ.get("PIPE_AUTH_APP_ORIGIN"):
    app.dependency_overrides[get_auth_context] = fixture_actor


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    inputs = (await request.json())["input"]
    vector = [1.0] + [0.0] * 1023
    return {"object": "list", "model": "fixture",
            "data": [{"object": "embedding", "index": index, "embedding": vector}
                     for index in range(len(inputs))]}
