"""Malformed source proposals cannot race a sibling into acquisition."""
import asyncio

import pytest

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.errors import ResearchURLRejected
from auto_agents_2.models import SourceEvidence
from auto_agents_2.research import ResearchService
from auto_agents_2.store import Store


@pytest.mark.parametrize('authorizations', [None, []])
@pytest.mark.parametrize('invalid', ['file:///unread-private-fixture',
    'https://EXAMPLE_USER:UNMISTAKABLE_PLACEHOLDER@docs.example/page',
    'https://docs.example/page?api_key=UNMISTAKABLE_PLACEHOLDER'])
async def test_all_source_syntax_precedes_task_dns_capture_and_ledger_start(tmp_path, monkeypatch, authorizations, invalid):
    service = ResearchService(ArtifactStore(Store(tmp_path).root), document_authorizations=authorizations)
    def forbidden(*args, **kwargs):
        pytest.fail('Invalid source syntax cannot schedule, resolve, capture or spend a document attempt')
    class NoLedger:
        start = forbidden
    service.ledger = NoLedger()
    monkeypatch.setattr(service, 'capture', forbidden)
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', forbidden)
    with monkeypatch.context() as scheduling:
        scheduling.setattr(asyncio, 'create_task', forbidden)
        with pytest.raises(ResearchURLRejected):
            await service.verify([SourceEvidence(url='https://docs.example/valid', claim='valid sibling'),
                                  SourceEvidence(url=invalid, claim='invalid later source')])
