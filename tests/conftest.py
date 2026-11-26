from collections.abc import Generator

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import mock_tally_server
from app.db import Base, get_db
from app.main import app, get_tally_client
from app.services.tally_xml import TallyClient


class _MockTallyTransport(httpx.BaseTransport):
    """Bridges synchronous httpx.Client calls directly to mock_tally_server.process_tally_xml."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        xml_out = mock_tally_server.process_tally_xml(request.content)
        return httpx.Response(
            status_code=200,
            headers={"content-type": "application/xml"},
            content=xml_out.encode("utf-8"),
        )


@pytest.fixture()
def db_session(tmp_path) -> Generator[Session, None, None]:
    db_file = tmp_path / "test_tallyflow.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, future=True)
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def api_client(db_session: Session) -> Generator[TestClient, None, None]:
    mock_tally_server.IMPORTED_VOUCHERS.clear()
    mock_tally_server.NEXT_MASTER_ID = 5000

    def _override_db():
        yield db_session

    def _override_tally():
        return TallyClient(base_url="http://mock-tally:9000", transport=_MockTallyTransport())

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_tally_client] = _override_tally

    with TestClient(app) as client:
        yield client

    app.dependency_overrides.clear()
