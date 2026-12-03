"""Opt-in native wake button. No wake runs without an explicit press."""

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import OmodaJaecooCoordinator
from .entity import OmodaJaecooEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    if coordinator.controls_enabled:
        async_add_entities(
            OmodaJaecooWakeButton(coordinator, vin) for vin in coordinator.selected_vins
        )


class OmodaJaecooWakeButton(OmodaJaecooEntity, ButtonEntity):
    """Show wake feedback independently of lock and conditioning."""

    _attr_translation_key = "wake"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: OmodaJaecooCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "wake")

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.controls_available

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        attributes = {
            "last_wake_status": self.coordinator.last_wake_status.get(
                self._vin, "not_requested"
            )
        }
        if report := self.coordinator.last_wake_report.get(self._vin):
            attributes["last_wake_report_time"] = report.isoformat()
        return attributes

    async def async_press(self) -> None:
        await self.coordinator.async_wake(self._vin)