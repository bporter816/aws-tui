import pytest

from awsnav.demo import demo_session
from awsnav.engine import Engine
from awsnav.invoker import Invoker
from awsnav.spec import Registry


@pytest.fixture(scope="module")
def env():
    with demo_session() as (session, ids):
        yield Engine(Registry.load(), Invoker(session)), ids
