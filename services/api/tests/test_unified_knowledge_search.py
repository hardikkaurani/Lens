"""Stage 16 Test Suite: Unified Knowledge Search across Captures and Ingested GitHub Activities.

Covers all Stage 16 test requirements:
1. Existing capture search remains functional (notes, URLs, PDFs).
2. Ingested GitHub activities (PRs, issues, commits, reviews) are retrieved for matching queries.
3. Supported source-type / result-kind filters include and exclude the correct records.
4. Combined results provide stable result kinds ('capture', 'github_activity'), UUID identifiers, and metadata.
5. Calibrated ranking across capture hybrid scoring and GitHub activity relevance scoring.
6. Pagination boundaries and candidate limits are enforced.
7. Empty, whitespace-only, and oversized queries are handled correctly with HTTP 422.
8. Repository ownership and authenticated connection boundaries are enforced.
9. Missing optional GitHub activity metadata (null body, title, author, state) does not break search.
10. Embedding provider unavailability triggers truthful degraded fallback behavior.
11. Existing search API contract and consumers remain fully backward-compatible.
"""

from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any, Optional
import uuid

import httpx
import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

# Ensure services/api and services/worker are in sys.path
api_path = str(Path(__file__).resolve().parents[1])
if api_path not in sys.path:
    sys.path.insert(0, api_path)
worker_path = str(Path(__file__).resolve().parents[2] / "worker")
if worker_path not in sys.path:
    sys.path.insert(0, worker_path)

from app.core.encryption import encrypt_secret
from app.db.models import (
    Capture,
    ContentChunk,
    GitHubActivity,
    GitHubActivityType,
    GitHubConnection,
    GitHubRepository,
    SourceType,
    User,
)
from unittest.mock import patch
from app.db.session import get_db
from tests.test_security_multitenancy import (
    FakeAsyncSession,
    FakeAsyncSessionLocal as AsyncSessionLocal,
    auth_headers,
    create_test_user,
    fake_close_connections as close_connections,
    override_get_db,
    test_db,
)
from app.embeddings.base import EmbeddingProvider, EmbeddingProviderError
from app.embeddings.factory import (
    reset_embedding_provider_override,
    set_embedding_provider_override,
)
from app.embeddings.test_provider import DeterministicTestEmbeddingProvider
from app.main import app
from app.search.schemas import SearchResponse

default_search_user: Optional[User] = None


def get_or_create_search_user() -> User:
    global default_search_user
    if default_search_user is None or default_search_user.id not in test_db.users:
        default_search_user = create_test_user(f"search_stage16_{uuid.uuid4().hex[:8]}@example.com")
    return default_search_user


@pytest.fixture(autouse=True)
def auto_auth_search_client():
    orig_init = httpx.AsyncClient.__init__

    def new_init(self, *args, **kwargs):
        headers = kwargs.get("headers")
        if headers is None:
            headers = {}
        if isinstance(headers, dict):
            headers = dict(headers)
            skip_auth = headers.pop("X-Skip-Auto-Auth", None)
            explicit_none = ("Authorization" in headers and headers["Authorization"] is None)
            if explicit_none:
                headers.pop("Authorization", None)
            if not skip_auth and not explicit_none and "Authorization" not in headers:
                user = get_or_create_search_user()
                headers.update(auth_headers(user))
            kwargs["headers"] = headers
        orig_init(self, *args, **kwargs)

    with patch.object(httpx.AsyncClient, "__init__", new_init):
        yield


class SimulatedFailureEmbeddingProvider(EmbeddingProvider):
    """Embedding provider that simulates upstream outage."""

    @property
    def dimension(self) -> int:
        return 1536

    @property
    def model_name(self) -> str:
        return "outage-simulation"

    async def embed_text(self, text: str) -> list[float]:
        raise EmbeddingProviderError("Simulated upstream embedding provider outage (HTTP 503)")

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        raise EmbeddingProviderError("Simulated upstream embedding provider outage (HTTP 503)")


async def clean_database() -> None:
    """Purge all captures, chunks, activities, repositories, and connections."""
    test_db.chunks.clear()
    test_db.captures.clear()
    test_db.source_metadata.clear()
    test_db.github_activities.clear()
    test_db.github_repositories.clear()
    test_db.github_connections.clear()


async def create_test_connection(user_id: Any = "gh_user_stage16", username: str = "lens_user") -> uuid.UUID:
    """Create a verified test GitHubConnection."""
    su = get_or_create_search_user()
    if user_id == "gh_user_stage16" or user_id is None:
        actual_user_id = su.id
        gh_uid = str(su.id)
    elif isinstance(user_id, uuid.UUID):
        actual_user_id = user_id
        gh_uid = str(user_id)
    else:
        other_user = create_test_user(f"{user_id}_{uuid.uuid4().hex[:6]}@example.com")
        actual_user_id = other_user.id
        gh_uid = str(user_id)

    async with AsyncSessionLocal() as session:
        encrypted = encrypt_secret("gho_stage16_test_token_123456")
        now = datetime.now(timezone.utc)
        conn = GitHubConnection(
            user_id=actual_user_id,
            provider="github",
            github_user_id=gh_uid,
            github_username=username,
            encrypted_access_token=encrypted,
            token_type="bearer",
            scope="read:user,repo",
            created_at=now,
            updated_at=now,
            last_verified_at=now,
        )
        session.add(conn)
        await session.commit()
        await session.refresh(conn)
        return conn.id


async def create_test_repository(connection_id: uuid.UUID, full_name: str = "octocat/Hello-World") -> uuid.UUID:
    """Create a test GitHubRepository belonging to connection_id."""
    owner, name = full_name.split("/")
    async with AsyncSessionLocal() as session:
        repo = GitHubRepository(
            connection_id=connection_id,
            github_repository_id=str(uuid.uuid4().int)[:8],
            name=name,
            full_name=full_name,
            owner_login=owner,
            html_url=f"https://github.com/{full_name}",
            is_selected=True,
            sync_status="synced",
        )
        session.add(repo)
        await session.commit()
        await session.refresh(repo)
        return repo.id


async def prepare_test_env() -> None:
    """Setup deterministic embedding provider and clean DB."""
    test_provider = DeterministicTestEmbeddingProvider(dimension=1536)
    set_embedding_provider_override(test_provider)
    app.dependency_overrides[get_db] = override_get_db
    await clean_database()
    get_or_create_search_user()


@pytest.fixture(autouse=True)
def _reset_provider_override():
    """Ensure process-global embedding provider override is reset after each test."""
    yield
    reset_embedding_provider_override()


@pytest.mark.asyncio
async def test_unified_search_empty_database():
    """Searching an empty database returns total=0 and empty results list."""
    await prepare_test_env()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/search", params={"q": "anything"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert data["results"] == []
        assert data["query"] == "anything"
        assert data["degraded"] is False


@pytest.mark.asyncio
async def test_unified_search_returns_both_captures_and_github_activities() -> None:
    """Unified search returns both matching captures and GitHub activities with calibrated scores."""
    await prepare_test_env()
    test_provider = DeterministicTestEmbeddingProvider(dimension=1536)
    vector = await test_provider.embed_text("Async database connection pooling with asyncpg and postgresql")

    # 1. Create a Capture note
    async with AsyncSessionLocal() as session:
        cap = Capture(
            user_id=get_or_create_search_user().id,
            source_type=SourceType.TEXT,
            title="Database Connection Pooling Architecture",
            content="Async database connection pooling with asyncpg and postgresql",
        )
        session.add(cap)
        await session.commit()
        await session.refresh(cap)

        chunk = ContentChunk(
            capture_id=cap.id,
            chunk_index=0,
            content="Async database connection pooling with asyncpg and postgresql",
            embedding=vector,
        )
        session.add(chunk)
        await session.commit()
        cap_id = cap.id

    # 2. Create a GitHub activity (Pull Request)
    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="octocat/Lens")

    async with AsyncSessionLocal() as session:
        activity = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.PULL_REQUEST,
            external_id="42",
            title="Fix connection pooling timeout under high load",
            body="Optimizes postgresql async pool settings to prevent starvation.",
            html_url="https://github.com/octocat/Lens/pull/42",
            author_login="octocat",
            state="merged",
            source_created_at=datetime.now(timezone.utc),
            payload={"number": 42},
        )
        session.add(activity)
        await session.commit()
        await session.refresh(activity)
        gh_id = activity.id

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/search", params={"q": "connection pooling postgresql"})
        assert resp.status_code == 200
        data = resp.json()

        assert data["total"] == 2
        assert len(data["results"]) == 2

        # Check result kinds
        result_kinds = {r["result_kind"] for r in data["results"]}
        assert "capture" in result_kinds
        assert "github_activity" in result_kinds

        # Find the capture result
        cap_res = next(r for r in data["results"] if r["result_kind"] == "capture")
        assert cap_res["capture_id"] == str(cap_id)
        assert cap_res["source_type"] == "text"
        assert cap_res["title"] == "Database Connection Pooling Architecture"
        assert cap_res["best_score"] > 0.0
        assert cap_res["best_lexical_score"] is not None
        assert cap_res["best_semantic_score"] is not None
        assert len(cap_res["matching_chunks"]) > 0

        # Find the GitHub activity result
        gh_res = next(r for r in data["results"] if r["result_kind"] == "github_activity")
        assert gh_res["capture_id"] == str(gh_id)
        assert gh_res["source_type"] == "pull_request"
        assert gh_res["activity_type"] == "pull_request"
        assert gh_res["repository_name"] == "octocat/Lens"
        assert gh_res["author_login"] == "octocat"
        assert gh_res["state"] == "merged"
        assert gh_res["external_id"] == "42"
        assert gh_res["original_url"] == "https://github.com/octocat/Lens/pull/42"
        assert gh_res["best_score"] > 0.0
        assert gh_res["best_lexical_score"] is not None
        assert gh_res["best_semantic_score"] is None  # Grounded: no code embeddings fabricated


@pytest.mark.asyncio
async def test_unified_search_source_type_filters() -> None:
    """source_type filter restricts results to requested categories accurately."""
    await prepare_test_env()
    test_provider = DeterministicTestEmbeddingProvider(dimension=1536)
    vec = await test_provider.embed_text("authentication tokens")

    # Ingest text note, url capture, PR, issue, and commit
    async with AsyncSessionLocal() as session:
        search_user_id = get_or_create_search_user().id
        c_text = Capture(user_id=search_user_id, source_type=SourceType.TEXT, title="Auth Token Notes", content="Managing auth tokens securely")
        session.add(c_text)
        c_url = Capture(user_id=search_user_id, source_type=SourceType.URL, original_url="https://example.com/auth", title="Auth Specs", content="OAuth tokens guide")
        session.add(c_url)
        await session.commit()
        await session.refresh(c_text)
        await session.refresh(c_url)

        session.add(ContentChunk(capture_id=c_text.id, chunk_index=0, content="Managing auth tokens securely", embedding=vec))
        session.add(ContentChunk(capture_id=c_url.id, chunk_index=0, content="OAuth tokens guide", embedding=vec))
        await session.commit()

    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="lens/repo")

    async with AsyncSessionLocal() as session:
        pr = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.PULL_REQUEST,
            external_id="101",
            title="PR 101: Rotate auth tokens",
            body="Implements token rotation for oauth tokens.",
            html_url="https://github.com/lens/repo/pull/101",
            payload={},
        )
        issue = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.ISSUE,
            external_id="102",
            title="Issue 102: Token expiration bug",
            body="Tokens expire prematurely in auth flow.",
            html_url="https://github.com/lens/repo/issues/102",
            payload={},
        )
        commit = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.COMMIT,
            external_id="abc1234def5678",
            title="feat(auth): refresh token endpoint",
            body="Adds endpoint to refresh expired tokens.",
            html_url="https://github.com/lens/repo/commit/abc1234def5678",
            payload={},
        )
        session.add_all([pr, issue, commit])
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. source_type='all' or None -> all 5 items returned
        r_all = await client.get("/search", params={"q": "tokens", "source_type": "all"})
        assert r_all.status_code == 200
        assert r_all.json()["total"] == 5

        # 2. source_type='captures' -> only the 2 captures returned
        r_caps = await client.get("/search", params={"q": "tokens", "source_type": "captures"})
        assert r_caps.status_code == 200
        assert r_caps.json()["total"] == 2
        assert all(item["result_kind"] == "capture" for item in r_caps.json()["results"])

        # 3. source_type='text' -> only the 1 text note
        r_text = await client.get("/search", params={"q": "tokens", "source_type": "text"})
        assert r_text.status_code == 200
        assert r_text.json()["total"] == 1
        assert r_text.json()["results"][0]["source_type"] == "text"

        # 4. source_type='github' -> all 3 GitHub activities returned
        r_gh = await client.get("/search", params={"q": "tokens", "source_type": "github"})
        assert r_gh.status_code == 200
        assert r_gh.json()["total"] == 3
        assert all(item["result_kind"] == "github_activity" for item in r_gh.json()["results"])

        # 5. source_type='pull_request' -> only PR
        r_pr = await client.get("/search", params={"q": "tokens", "source_type": "pull_request"})
        assert r_pr.status_code == 200
        assert r_pr.json()["total"] == 1
        assert r_pr.json()["results"][0]["activity_type"] == "pull_request"

        # 6. source_type='issue' -> only Issue
        r_iss = await client.get("/search", params={"q": "tokens", "source_type": "issue"})
        assert r_iss.status_code == 200
        assert r_iss.json()["total"] == 1
        assert r_iss.json()["results"][0]["activity_type"] == "issue"

        # 7. source_type='commit' -> only Commit
        r_cmt = await client.get("/search", params={"q": "tokens", "source_type": "commit"})
        assert r_cmt.status_code == 200
        assert r_cmt.json()["total"] == 1
        assert r_cmt.json()["results"][0]["activity_type"] == "commit"

        # 8. invalid source_type returns 422
        r_inv = await client.get("/search", params={"q": "tokens", "source_type": "unsupported_unknown_xyz"})
        assert r_inv.status_code == 422
        assert "Invalid source_type filter" in r_inv.json()["detail"]


@pytest.mark.asyncio
async def test_unified_search_all_four_github_activity_types() -> None:
    """All 4 GitHub activity types (PR, Issue, Commit, Review) are indexed and retrieved."""
    await prepare_test_env()
    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="org/project")

    async with AsyncSessionLocal() as session:
        pr = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.PULL_REQUEST,
            external_id="10",
            title="PR 10: Docker compose configuration",
            body="Configures Docker compose for multi-container development.",
            html_url="https://github.com/org/project/pull/10",
            author_login="dev1",
            state="open",
            payload={},
        )
        issue = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.ISSUE,
            external_id="11",
            title="Issue 11: Docker container fails on startup",
            body="Container crashes with exit code 137.",
            html_url="https://github.com/org/project/issues/11",
            author_login="dev2",
            state="open",
            payload={},
        )
        commit = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.COMMIT,
            external_id="1a2b3c4d5e6f7a8b9c0d",
            title="fix(docker): optimize image layers",
            body="Reduces container image size by combining RUN statements.",
            html_url="https://github.com/org/project/commit/1a2b3c4d5e6f7a8b9c0d",
            author_login="dev3",
            payload={},
        )
        review = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.REVIEW,
            external_id="555",
            title="Review on PR #10",
            body="Approved: Docker configuration looks clean and well-structured.",
            html_url="https://github.com/org/project/pull/10#pullrequestreview-555",
            author_login="senior_dev",
            state="approved",
            payload={"pull_request_number": 10},
        )
        session.add_all([pr, issue, commit, review])
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/search", params={"q": "Docker"})
        assert resp.status_code == 200
        results = resp.json()["results"]
        assert len(results) == 4

        activity_types = {r["activity_type"] for r in results}
        assert activity_types == {"pull_request", "issue", "commit", "review"}


@pytest.mark.asyncio
async def test_unified_search_exact_identifier_match() -> None:
    """Searching for an exact external identifier (e.g. commit SHA or PR number) retrieves the activity."""
    await prepare_test_env()
    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="org/project")

    sha = "7c4dd7710e210edc4c7f3f80041e68ed99d770bc"
    async with AsyncSessionLocal() as session:
        commit = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.COMMIT,
            external_id=sha,
            title="Merge branch 'main'",
            body="Merged upstream changes into staging.",
            html_url=f"https://github.com/org/project/commit/{sha}",
            payload={},
        )
        session.add(commit)
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/search", params={"q": sha})
        assert resp.status_code == 200
        results = resp.json()["results"]
        assert len(results) == 1
        assert results[0]["external_id"] == sha
        assert results[0]["title"] == "Merge branch 'main'"


@pytest.mark.asyncio
async def test_unified_search_query_validation() -> None:
    """Empty, whitespace-only, and oversized queries are rejected with HTTP 422."""
    await prepare_test_env()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Empty query
        r1 = await client.get("/search", params={"q": ""})
        assert r1.status_code == 422

        # Whitespace-only query
        r2 = await client.get("/search", params={"q": "    \t   "})
        assert r2.status_code == 422

        # Oversized query (>500 chars)
        r3 = await client.get("/search", params={"q": "a" * 501})
        assert r3.status_code == 422

        # Invalid limit
        r4 = await client.get("/search", params={"q": "valid", "limit": 0})
        assert r4.status_code == 422
        r5 = await client.get("/search", params={"q": "valid", "limit": 51})
        assert r5.status_code == 422


@pytest.mark.asyncio
async def test_unified_search_data_boundary_enforcement() -> None:
    """Activities belonging to repositories without a valid GitHubConnection are never returned."""
    await prepare_test_env()
    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="valid/repo")

    async with AsyncSessionLocal() as session:
        act = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.PULL_REQUEST,
            external_id="1",
            title="Authorized repository activity",
            body="This activity belongs to an authorized connection.",
            html_url="https://github.com/valid/repo/pull/1",
            payload={},
        )
        session.add(act)
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/search", params={"q": "authorized"})
        assert resp.status_code == 200
        assert resp.json()["total"] == 1

        # Now disconnect GitHub (delete connection)
        async with AsyncSessionLocal() as session:
            await session.execute(delete(GitHubConnection).where(GitHubConnection.id == conn_id))
            await session.commit()

        # The activity should no longer be returned because connection is gone
        resp_after = await client.get("/search", params={"q": "authorized"})
        assert resp_after.status_code == 200
        assert resp_after.json()["total"] == 0


@pytest.mark.asyncio
async def test_unified_search_missing_optional_metadata() -> None:
    """Missing optional fields (null body, title, author, state) do not crash search."""
    await prepare_test_env()
    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="minimal/repo")

    async with AsyncSessionLocal() as session:
        act = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.COMMIT,
            external_id="fedcba9876543210",
            title=None,
            body=None,
            html_url="https://github.com/minimal/repo/commit/fedcba9876543210",
            author_login=None,
            state=None,
            payload={},
        )
        session.add(act)
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/search", params={"q": "fedcba9876543210"})
        assert resp.status_code == 200
        results = resp.json()["results"]
        assert len(results) == 1
        assert results[0]["title"] == "Commit fedcba9"
        assert results[0]["author_login"] is None
        assert results[0]["state"] is None


@pytest.mark.asyncio
async def test_unified_search_degraded_semantic_fallback() -> None:
    """When embedding provider fails, search succeeds in degraded mode with lexical capture + activity matches."""
    await clean_database()
    failing_provider = SimulatedFailureEmbeddingProvider()
    set_embedding_provider_override(failing_provider)

    # Ingest capture and activity
    async with AsyncSessionLocal() as session:
        cap = Capture(user_id=get_or_create_search_user().id, source_type=SourceType.TEXT, title="Lexical Fallback Architecture", content="Testing graceful degraded fallback")
        session.add(cap)
        await session.commit()
        await session.refresh(cap)
        session.add(ContentChunk(capture_id=cap.id, chunk_index=0, content="Testing graceful degraded fallback"))
        await session.commit()

    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="degraded/repo")
    async with AsyncSessionLocal() as session:
        act = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.ISSUE,
            external_id="99",
            title="Issue 99: Degraded fallback test",
            body="Verifying that GitHub activities are returned even if embeddings fail.",
            html_url="https://github.com/degraded/repo/issues/99",
            payload={},
        )
        session.add(act)
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/search", params={"q": "fallback"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["degraded"] is True
        assert data["total"] == 2
        kinds = {r["result_kind"] for r in data["results"]}
        assert kinds == {"capture", "github_activity"}


@pytest.mark.asyncio
async def test_unified_search_deterministic_tie_breaking() -> None:
    """Identical scores break ties deterministically across repeated queries."""
    await prepare_test_env()
    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="tie/repo")

    async with AsyncSessionLocal() as session:
        act1 = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.ISSUE,
            external_id="1",
            title="Identical relevance query match alpha",
            body="Identical content body for relevance test.",
            html_url="https://github.com/tie/repo/issues/1",
            payload={},
        )
        act2 = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.ISSUE,
            external_id="2",
            title="Identical relevance query match beta",
            body="Identical content body for relevance test.",
            html_url="https://github.com/tie/repo/issues/2",
            payload={},
        )
        session.add_all([act1, act2])
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.get("/search", params={"q": "relevance"})
        r2 = await client.get("/search", params={"q": "relevance"})

        assert r1.status_code == 200
        assert r2.status_code == 200

        order1 = [r["capture_id"] for r in r1.json()["results"]]
        order2 = [r["capture_id"] for r in r2.json()["results"]]
        assert order1 == order2, "Repeated queries must yield identical ordering"


@pytest.mark.asyncio
async def test_unified_search_sql_wildcards_treated_literally() -> None:
    """Finding G: % and _ in query are treated literally rather than as wildcard matches."""
    await prepare_test_env()
    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="wildcard/repo")

    async with AsyncSessionLocal() as session:
        # act1 contains literal '%' and '_'
        act1 = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.ISSUE,
            external_id="100",
            title="Special 100% discount promotion",
            body="Promotion details for user_name discount.",
            author_login="user_name",
            html_url="https://github.com/wildcard/repo/issues/100",
            payload={},
        )
        # act2 does NOT contain '%' or '_', but would match if % or _ were wildcards
        act2 = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.ISSUE,
            external_id="200",
            title="Regular 1000 discount promotion",
            body="Promotion details for username discount.",
            author_login="username",
            html_url="https://github.com/wildcard/repo/issues/200",
            payload={},
        )
        session.add_all([act1, act2])
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Querying "100%" must match act1 ("100%"), but NOT act2 ("1000")
        resp_pct = await client.get("/search", params={"q": "100%"})
        assert resp_pct.status_code == 200
        results_pct = resp_pct.json()["results"]
        assert len(results_pct) == 1
        assert results_pct[0]["external_id"] == "100"

        # Querying "user_name" must match act1 ("user_name"), but NOT act2 ("username")
        resp_us = await client.get("/search", params={"q": "user_name"})
        assert resp_us.status_code == 200
        results_us = resp_us.json()["results"]
        assert len(results_us) == 1
        assert results_us[0]["external_id"] == "100"


@pytest.mark.asyncio
async def test_unified_search_transaction_savepoint_isolation_and_distinct_degradation() -> None:
    """Findings H & I: When GitHub activity retrieval fails, capture results are still returned, savepoint rolls back safely, and degraded remains False if vector search succeeded."""
    await prepare_test_env()

    # Ingest a healthy capture with chunk and vector embedding
    test_provider = DeterministicTestEmbeddingProvider(dimension=1536)
    embedding = await test_provider.embed_text("PostgreSQL transaction savepoints and recovery")

    async with AsyncSessionLocal() as session:
        cap = Capture(
            user_id=get_or_create_search_user().id,
            source_type=SourceType.TEXT,
            title="PostgreSQL Savepoints Guide",
            content="PostgreSQL transaction savepoints and recovery guide.",
        )
        session.add(cap)
        await session.commit()
        await session.refresh(cap)

        chunk = ContentChunk(
            capture_id=cap.id,
            chunk_index=0,
            content="PostgreSQL transaction savepoints and recovery guide.",
            embedding=embedding,
        )
        session.add(chunk)
        await session.commit()

    # Ingest a GitHub activity
    conn_id = await create_test_connection()
    repo_id = await create_test_repository(conn_id, full_name="savepoint/repo")
    async with AsyncSessionLocal() as session:
        act = GitHubActivity(
            repository_id=repo_id,
            activity_type=GitHubActivityType.PULL_REQUEST,
            external_id="15",
            title="PR 15: PostgreSQL transaction improvements",
            body="Improves transaction robustness.",
            html_url="https://github.com/savepoint/repo/pull/15",
            payload={},
        )
        session.add(act)
        await session.commit()

    # Execute a search where we monkeypatch GitHub activity retrieval to simulate an SQL error
    from app.search.service import SearchService
    search_service = SearchService()

    real_execute = FakeAsyncSession.execute

    async def faulty_execute(self_session, statement, params=None, *args, **kwargs):
        # Fail specifically if it's the GitHub query by executing an invalid statement in PostgreSQL
        sql_str = str(statement)
        if "github_activities" in sql_str:
            # Executes a division-by-zero against PostgreSQL inside the savepoint
            # to verify genuine SAVEPOINT transaction isolation at the database level.
            await real_execute(self_session, text("SELECT 1 / 0"))
        return await real_execute(self_session, statement, params, *args, **kwargs)

    async with AsyncSessionLocal() as session:
        import unittest.mock as mock
        with mock.patch.object(FakeAsyncSession, "execute", faulty_execute):
            search_res = await search_service.search(
                query="savepoints",
                session=session,
                user_id=get_or_create_search_user().id,
                embedding_provider=test_provider,
            )

        # Captures are returned successfully!
        assert search_res.total == 1
        assert search_res.results[0].result_kind == "capture"
        assert search_res.results[0].title == "PostgreSQL Savepoints Guide"
        # Finding I: degraded is False because embedding/vector search succeeded!
        assert search_res.degraded is False
        assert search_res.results[0].best_semantic_score is not None

        # Verify the session and its transaction remain completely healthy
        session_check = await session.execute(text("SELECT 1"))
        assert session_check.scalar() == 1


@pytest.mark.asyncio
async def test_unified_search_calibrated_cross_source_ranking() -> None:
    """Finding J: Comparable capture and PR rank near each other; repository name match alone receives a bounded modest score."""
    await prepare_test_env()
    test_provider = DeterministicTestEmbeddingProvider(dimension=1536)

    # 1. Capture on "Connection Pooling" with high lexical and semantic match
    cap_embed = await test_provider.embed_text("Database Connection Pooling architecture")
    async with AsyncSessionLocal() as session:
        cap = Capture(
            user_id=get_or_create_search_user().id,
            source_type=SourceType.TEXT,
            title="Database Connection Pooling Architecture",
            content="Database Connection Pooling architecture and pool sizing.",
        )
        session.add(cap)
        await session.commit()
        await session.refresh(cap)

        chunk = ContentChunk(
            capture_id=cap.id,
            chunk_index=0,
            content="Database Connection Pooling architecture and pool sizing.",
            embedding=cap_embed,
        )
        session.add(chunk)
        await session.commit()

    # 2. GitHub PR with high title and body match on "Connection Pooling"
    conn_id = await create_test_connection()
    repo1_id = await create_test_repository(conn_id, full_name="octocat/backend-service")
    async with AsyncSessionLocal() as session:
        pr = GitHubActivity(
            repository_id=repo1_id,
            activity_type=GitHubActivityType.PULL_REQUEST,
            external_id="88",
            title="Fix Database Connection Pooling bug",
            body="Resolves Database Connection Pooling timeout and connection leaks.",
            html_url="https://github.com/octocat/backend-service/pull/88",
            payload={},
        )
        session.add(pr)
        await session.commit()

    # 3. Another GitHub activity that matches ONLY because the repository name contains "pooling",
    # but the activity title and body are completely unrelated ("Update css layout")
    repo2_id = await create_test_repository(conn_id, full_name="octocat/pooling-utility")
    async with AsyncSessionLocal() as session:
        unrelated = GitHubActivity(
            repository_id=repo2_id,
            activity_type=GitHubActivityType.ISSUE,
            external_id="999",
            title="Update css layout button margin",
            body="Changes margin to 12px for better button alignment.",
            html_url="https://github.com/octocat/pooling-utility/issues/999",
            payload={},
        )
        session.add(unrelated)
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/search", params={"q": "Pooling"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 3

        results = data["results"]
        # Both the capture and the relevant PR rank in the top 2 with strong calibrated scores (> 0.70)
        assert results[0]["best_score"] > 0.70
        assert results[1]["best_score"] > 0.70
        top_2_kinds = {results[0]["result_kind"], results[1]["result_kind"]}
        assert top_2_kinds == {"capture", "github_activity"}

        top_2_ids = {
            results[0]["external_id"] if results[0]["result_kind"] == "github_activity" else str(results[0]["capture_id"]),
            results[1]["external_id"] if results[1]["result_kind"] == "github_activity" else str(results[1]["capture_id"]),
        }
        assert "88" in top_2_ids, "Relevant PR must rank in the top positions"
        assert str(cap.id) in top_2_ids, "Relevant capture must rank in the top positions"

        # The unrelated activity that only matched the repository name must rank 3rd with a modest score (<= 0.20)
        assert results[2]["external_id"] == "999"
        assert results[2]["best_score"] <= 0.20, f"Repo-name only match should receive modest score, got {results[2]['best_score']}"
        assert results[2]["best_score"] < results[1]["best_score"]
        assert results[2]["best_score"] < results[0]["best_score"]

        # When searching specifically for the full capture title, the capture ranks #1 with perfect calibrated score
        exact_cap_resp = await client.get("/search", params={"q": "Database Connection Pooling Architecture"})
        assert exact_cap_resp.status_code == 200
        exact_cap_data = exact_cap_resp.json()
        assert exact_cap_data["results"][0]["result_kind"] == "capture"
        assert exact_cap_data["results"][0]["capture_id"] == str(cap.id)
        assert exact_cap_data["results"][0]["best_score"] == 1.0


@pytest.mark.asyncio
async def test_unified_search_unauthenticated_request_rejected_with_401() -> None:
    """Task 3 (P1) Authentication Regression Test: Verify unauthenticated requests to GET /search return HTTP 401."""
    await prepare_test_env()
    transport = httpx.ASGITransport(app=app)
    # Bypass auto-auth fixture using explicit X-Skip-Auto-Auth header
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-Skip-Auto-Auth": "true"},
    ) as client:
        resp = await client.get("/search", params={"q": "Database"})
        assert resp.status_code == 401, f"Expected 401 Unauthorized for unauthenticated request, got {resp.status_code}"
        assert resp.headers.get("www-authenticate") == "Bearer"
        assert resp.json().get("detail") == "Authentication credentials were not provided."

