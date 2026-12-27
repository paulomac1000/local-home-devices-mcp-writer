import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest

import rehearsal_support


@pytest.fixture(scope="session")
def session_dir(tmp_path_factory):
    return rehearsal_support.session_dir.__wrapped__(tmp_path_factory)


@pytest.fixture(scope="session")
def session_suffix():
    return rehearsal_support._session_suffix_value()


@pytest.fixture(scope="session")
def session_dropin_state(session_suffix):
    yield from rehearsal_support.session_dropin_state.__wrapped__(session_suffix)


@pytest.fixture(scope="session")
def standards_src():
    return rehearsal_support.provisioned_standards_src()


@pytest.fixture(scope="session")
def candidate_zip(session_dir):
    return rehearsal_support.candidate_zip.__wrapped__(session_dir)


@pytest.fixture(scope="session")
def candidate_metadata(candidate_zip):
    return rehearsal_support.build_candidate_metadata(candidate_zip)


@pytest.fixture(scope="session")
def quarantine_registry(session_dropin_state, session_dir):
    yield from rehearsal_support.quarantine_registry.__wrapped__(session_dropin_state, session_dir)


@pytest.fixture(scope="session")
def promotion_registry(session_dropin_state, session_dir):
    yield from rehearsal_support.promotion_registry.__wrapped__(session_dropin_state, session_dir)


@pytest.fixture(scope="session")
def foreign_image(session_suffix, session_dir):
    yield from rehearsal_support.foreign_image.__wrapped__(session_suffix, session_dir)
