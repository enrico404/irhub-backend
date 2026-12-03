from tests.test_remotes import _midea

from app.adapters.drivers.fake import FakeDevice, FakeDriver
from app.adapters.storage import Database
from app.domain.records import Sensor
from app.ir.frames import frame_to_hex
from app.services.devices import DeviceService
from app.services.gate import DeviceGate
from app.services.remotes import ImportedCode, RemoteService

RM4 = FakeDevice(ip="192.168.1.20", mac="aa:bb:cc:dd:ee:ff", devtype=0x51DA, name="RM4")


def _world():
    database = Database(":memory:")
    driver = FakeDriver([RM4])
    devices = DeviceService(database=database, driver=driver)
    device = devices.add_device(ip=RM4.ip, name="Soggiorno")
    database.add_sensor(Sensor(id="room", name="Stanza", adapter_type="manual", config={}))
    service = RemoteService(database=database, driver=driver, gate=DeviceGate())
    remote = service.add_remote(device.id, name="Clima", icon="ac")
    return database, driver, service, remote.id


def test_sending_a_temperature_updates_the_saved_target() -> None:
    database, _driver, service, remote_id = _world()
    service.import_codes(
        remote_id, [ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22)))]
    )
    assert service.update_remote(remote_id, target_c=None).target_c == 22

    service.send_midea_temperature(remote_id, 26)

    assert service.update_remote(remote_id, target_c=None).target_c == 26
    database.close()


def test_a_learned_temperature_button_updates_the_saved_target() -> None:
    database, _driver, service, remote_id = _world()
    service.import_codes(
        remote_id,
        [
            ImportedCode(name="power", frame_hex=frame_to_hex(_midea(22))),
            ImportedCode(name="up", frame_hex=frame_to_hex(_midea(24))),
        ],
    )

    service.send_code_by_name(remote_id, "up")

    assert service.update_remote(remote_id, target_c=None).target_c == 24
    database.close()
