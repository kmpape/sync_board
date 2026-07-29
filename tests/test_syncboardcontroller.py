from syncboard.syncboardcontroller import SyncBoardController


class FakeSerialConnection:
    def __init__(self, responses: list[str]):
        self.responses = responses
        self.calls: list[tuple[str, float]] = []

    def send_command(self, command: str, wait_time: float = 0.05) -> list[str]:
        self.calls.append((command, wait_time))
        return list(self.responses)


def test_send_command_uses_response_returned_by_serial_connection() -> None:
    connection = FakeSerialConnection(["ack"])
    controller = SyncBoardController(
        serial_connection=connection,
        port="/dev/test",
        baud_rate=2_000_000,
    )

    response = controller.send_command("command")

    assert response == "ack"
    assert connection.calls == [("command", 0)]


def test_send_command_passes_response_wait_time_to_serial_connection() -> None:
    connection = FakeSerialConnection(["ack", "measurement"])
    controller = SyncBoardController(
        serial_connection=connection,
        port="/dev/test",
        baud_rate=2_000_000,
    )

    response = controller.send_command("measure", wait_time=1.0)

    assert response == "measurement"
    assert connection.calls == [("measure", 1.0)]
