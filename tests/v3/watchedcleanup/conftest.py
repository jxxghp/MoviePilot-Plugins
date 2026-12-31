"""宿主 -p tests.conftest 提供隔离数据库、运行时组合和禁止真实网络的夹具。"""

from pathlib import Path

import pytest
from app.testing.bootstrap import prepare_v3_backend

prepare_v3_backend(Path(__file__).resolve().parents[3])


@pytest.fixture
def ui_nodes():
    """按渲染顺序展开 Vuetify JSON，供测试定位实际绑定。"""

    def walk(nodes):
        for node in nodes:
            yield node
            yield from walk(node.get("content", ()))

    return walk


@pytest.fixture
def db():
    """Add rows to bootstrap's isolated test DB and reclaim only rows added by this test."""
    from app.db.base import Base
    from app.db.session import get_session_factory
    from sqlalchemy import delete, func, select

    class Fixture:
        def __init__(self, session):
            self.session = session
            self.watermarks = {}

        def add(self, *rows):
            for row in rows:
                model = type(row)
                if model not in self.watermarks:
                    self.watermarks[model] = self.session.scalar(select(func.max(model.id))) or 0
                self.session.add(row)
            self.session.commit()
            return rows[0] if len(rows) == 1 else list(rows)

        def cleanup(self):
            self.session.rollback()
            order = {table: i for i, table in enumerate(Base.metadata.sorted_tables)}
            for model in sorted(self.watermarks, key=lambda model: order[model.__table__], reverse=True):
                self.session.execute(delete(model).where(model.id > self.watermarks[model]))
            self.session.commit()

    with get_session_factory()() as session:
        fixture = Fixture(session)
        try:
            yield fixture
        finally:
            fixture.cleanup()


@pytest.fixture(autouse=True)
def configure_plugin_chain_context(request):
    """Keep the real subscription transaction when running under the official plugin test harness."""
    if "configure_plugin_system_services" in request.fixturenames:
        # Standalone repository invokes the host's integration fixtures using -p tests.conftest.
        yield
        return

    import asyncio
    from dataclasses import fields
    from unittest.mock import MagicMock

    from app.application.chain.context import ChainRuntimeContext, configure_chain_runtime_context_provider
    from app.application.configuration import SystemConfigService, configure_system_config, reset_system_config
    from app.db.adapters.history.download import TransactionalDownloadHistoryRepository
    from app.db.adapters.history.transfer import TransactionalTransferHistoryRepository
    from app.db.adapters.subscription import TransactionalSubscriptionRepository
    from app.db.oper.systemconfig import SystemConfigOper
    from app.db.session import async_session_scope, get_session_factory
    from app.runtime.config import settings
    from app.runtime.events import EventManager
    from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
    from app.runtime.extensions.module.manager import ModuleManager
    from app.runtime.extensions.plugin.manager import PluginManager
    from app.runtime.stop import runtime_stop_state
    from app.startup.composition.configuration import build_chain_runtime_config
    from app.startup.composition.subscription import sync_subscription_mutation_scope
    from app.startup.initializers.chain import init_chain_ports, reset_chain_ports

    class Executor:
        async def run(self, operation):
            return await asyncio.to_thread(operation)

    factory = get_session_factory()
    system_config = SystemConfigOper()
    with factory() as session:
        system_config.load_snapshot(session)
    configure_system_config(SystemConfigService(repository=system_config, async_executor=Executor()))
    init_chain_ports()
    context = {field.name: MagicMock() for field in fields(ChainRuntimeContext)}
    context.update(
        subscription_repository=TransactionalSubscriptionRepository(
            sync_session=factory, async_session=async_session_scope
        ),
        sync_subscription_mutation_scope=sync_subscription_mutation_scope,
        download_history_repository=TransactionalDownloadHistoryRepository(
            sync_session=factory, async_session=async_session_scope
        ),
        transfer_history_repository=TransactionalTransferHistoryRepository(
            sync_session=factory, async_session=async_session_scope
        ),
        event_manager=EventManager(),
        module_manager=ModuleManager(),
        plugin_manager=PluginManager(),
        module_dispatcher_factory=ModuleInvocationDispatcher,
        configuration=build_chain_runtime_config(settings),
        configuration_provider=None,
        stop_state=runtime_stop_state,
        legacy_transfer_command=None,
        subscription_activity=None,
    )
    configure_chain_runtime_context_provider(lambda: ChainRuntimeContext(**context))
    try:
        yield
    finally:
        reset_chain_ports()
        reset_system_config()
        configure_chain_runtime_context_provider(None)
