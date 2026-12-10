import asyncio

from oncall_control_api.live import Broadcaster, build_dsn, format_sse


def test_build_dsn_drops_the_sqlalchemy_driver_and_keeps_the_password() -> None:
    assert (
        build_dsn("postgresql+psycopg://u:p%40ss@db:5432/oncall")
        == "postgresql://u:p%40ss@db:5432/oncall"
    )


def test_format_sse() -> None:
    assert format_sse("timeline", {"a": 1}, 7) == 'id: 7\nevent: timeline\ndata: {"a": 1}\n\n'


def test_slow_subscriber_does_not_block_others() -> None:
    async def scenario() -> tuple[int, int]:
        broadcaster = Broadcaster("postgresql://unused", queue_size=2)
        with broadcaster.subscribe() as slow, broadcaster.subscribe() as fast:
            for i in range(5):
                broadcaster.publish({"n": i})
                await fast.get()
            return slow.qsize(), fast.qsize()

    slow_size, fast_size = asyncio.run(scenario())
    assert slow_size == 2  # bounded: overflow is dropped, not buffered forever
    assert fast_size == 0
