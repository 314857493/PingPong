"""Wire one SQLite connection, registry, event bus and scheduler for a local service."""

from agents import Invocation
from errors import Problem
from local import DATA, private_dir
from registry import Registry
from repositories.room_repository import RoomRepository
from services.event_bus import EventBus
from services.room_service import RoomService
from services.scheduler import Scheduler


class Rooms(RoomService):
    def __init__(self):
        private_dir()
        self.empty_workspace = DATA / "empty-workspace"
        self.empty_workspace.mkdir(exist_ok=True)
        repo = RoomRepository(DATA / "rooms.sqlite3")
        registry = Registry(repo.db)
        bus = EventBus(repo.data_version)
        scheduler = Scheduler(repo, registry, bus, self.empty_workspace, Invocation)
        super().__init__(repo, registry, bus, scheduler)
        self.db = repo.db
        self.drafts = bus.drafts

    def work(self, room_id):
        self.scheduler.drain(room_id)
