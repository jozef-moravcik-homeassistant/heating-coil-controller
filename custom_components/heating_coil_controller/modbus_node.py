"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

modbus_node.py

Modbus Node – centralizovaná Modbus komunikácia pre Heating Coil zariadenia.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import *
from .dac_registry import DacDefinition, get_dac_definition

try:
    from pymodbus import FramerType
    from pymodbus.client import (
        ModbusSerialClient,
        ModbusTcpClient,
        ModbusUdpClient,
    )
    PYMODBUS_AVAILABLE = True
except ImportError:
    PYMODBUS_AVAILABLE = False

LOGGER = logging.getLogger(__name__)

# Verejné API core integrácie Modbus (služba modbus.write_register)
MODBUS_DOMAIN = "modbus"
MODBUS_SERVICE_WRITE_REGISTER = "write_register"

MODBUS_CMD_READ_HOLDING = 3   # Read Holding Registers
MODBUS_CMD_WRITE_SINGLE = 6   # Write Single Register
MODBUS_CMD_WRITE_MULTIPLE = 16  # Write Multiple Registers (0x10)


class ModbusNodeInstance:
    """Centralizovaná Modbus komunikačná inštancia.

    Jedno fyzické Modbus zariadenie (DAC) je reprezentované jedným ModbusNodeInstance.
    Viacero Heating Coil zariadení môže zdieľať jeden ModbusNodeInstance.
    asyncio.Lock zabezpečuje, že na jednom Modbus porte prebieha vždy len jedna komunikácia.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._lock = asyncio.Lock()

        # Modbus klient
        self.modbus_client = None
        self._modbus_client_params = None

        # Nastavenia – budú nastavené z __init__.py
        self.settings = self.Settings()

        # Posledný chybový kód (pre error_code sensor) – bitové príznaky
        self.error_code: int = MODBUS_ERROR_NONE

        # Komunikácia práve zlyháva – chyba sa zaloguje len raz, obnovenie tiež raz
        self._comm_failing: bool = False
        self.last_error: str | None = None

    @dataclasses.dataclass
    class Settings:
        modbus_connection_type: str = DEFAULT_MODBUS_CONNECTION_TYPE
        modbus_node_name: str = ""
        port: str = ""
        baudrate: int = DEFAULT_MODBUS_BAUDRATE
        bytesize: int = DEFAULT_MODBUS_BYTESIZE
        stopbits: int = DEFAULT_MODBUS_STOPBITS
        parity: str = DEFAULT_MODBUS_PARITY
        delay: float = DEFAULT_MODBUS_DELAY            # s – čakanie po otvorení spojenia (USB)
        message_wait_millisecond: int = DEFAULT_MODBUS_MESSAGE_WAIT
        timeout: float = DEFAULT_MODBUS_TIMEOUT
        host: str = ""
        rtu_conversion: bool = DEFAULT_MODBUS_RTU_CONVERSION   # TCP/UDP: RTU rámce (RTU over TCP/UDP)
        modbus_device_id: int = DEFAULT_MODBUS_DEVICE_ID
        dac_type: str = DEFAULT_DAC_TYPE   # name definície v dac.yaml

    @property
    def dac_definition(self) -> DacDefinition | None:
        """Definícia DAC z dac.yaml, alebo None ak chýba / je neplatná (špirály sú zablokované)."""
        return get_dac_definition(self.hass, self.settings.dac_type)

    @property
    def communication_ok(self) -> bool:
        """True, ak posledná Modbus komunikácia prebehla úspešne."""
        return not self._comm_failing

    def close_modbus_client(self):
        """Zatvorí Modbus klienta ak existuje."""
        if self.modbus_client is not None:
            try:
                if hasattr(self.modbus_client, 'close'):
                    self.modbus_client.close()
                    LOGGER.debug("ModbusNode [%s]: client closed", self._entry_id[:8])
            except Exception as e:  # noqa: BLE001 – zatvorenie nesmie zhodiť komunikáciu
                LOGGER.debug("ModbusNode [%s]: error closing client: %s", self._entry_id[:8], e)
            finally:
                self.modbus_client = None

    async def async_release_connection(self) -> None:
        """Close the Modbus client under the communication lock."""
        async with self._lock:
            self.close_modbus_client()

    async def modbus_communication(
        self,
        device_id: int,
        command: int,
        address: int,
        count: int | list[int],
    ) -> dict:
        """
        Univerzálna metóda pre Modbus komunikáciu – thread-safe cez asyncio.Lock.

        Args:
            device_id: Modbus ID zariadenia (1 Byte)
            command: Modbus funkčný kód (03=Read Holding, 06=Write Single, 16=Write Multiple)
            address: Modbus adresa (prvého) registra (2 Bytes)
            count: Počet registrov alebo hodnota na zápis (2 Bytes);
                pri 16 (0x10) zoznam hodnôt pre registre address, address+1, ...

        Returns:
            dict: {'success': bool, 'data': Any, 'error': str}
        """
        async with self._lock:
            result = await self._modbus_communication_unsafe(
                device_id, command, address, count
            )

        # Aktualizovať error_code sensor
        async_dispatcher_send(self.hass, f"{DOMAIN}_modbus_node_update_{self._entry_id}")

        return result

    async def _modbus_communication_unsafe(
        self,
        device_id: int,
        command: int,
        address: int,
        count: int | list[int],
    ) -> dict:
        """Vnútorná implementácia Modbus komunikácie (bez locku).

        Pri zlyhaní zatvorí klienta a automaticky vykoná jeden retry
        s novým pripojením.
        """
        max_attempts = 2

        for attempt in range(1, max_attempts + 1):
            result = await self._modbus_single_attempt(
                device_id, command, address, count, attempt,
            )

            # Pauza medzi správami na zbernici (message_wait_millisecond) –
            # drží sa pod lockom, takže ďalší rámec (retry alebo iný coil)
            # nemôže odísť skôr ako po uplynutí pauzy.
            await self._async_message_wait()

            if result['success']:
                self._log_recovered()
                return result

            # Zlyhanie – zatvoriť klienta aby sa pri ďalšom pokuse vytvoril nový
            LOGGER.debug(
                "ModbusNode [%s]: attempt %d/%d failed: %s – closing client for reconnect",
                self._entry_id[:8], attempt, max_attempts, result['error'],
            )
            self.close_modbus_client()

        # Všetky pokusy zlyhali
        self._log_failure(result['error'])
        return result

    # ------------------------------------------------------------------
    # Logovanie výpadku / obnovenia komunikácie (len raz)
    # ------------------------------------------------------------------
    def _log_failure(self, error: str | None) -> None:
        """Výpadok komunikácie sa zaloguje len PRVÝKRÁT, ďalšie chyby len v debug logu."""
        self.last_error = error
        if self._comm_failing:
            LOGGER.debug("ModbusNode [%s]: communication still failing: %s", self._entry_id[:8], error)
            return
        self._comm_failing = True
        LOGGER.warning(
            "ModbusNode [%s]: Modbus communication failed: %s "
            "(further errors are logged at debug level until communication is restored)",
            self._entry_id[:8], error,
        )

    def _log_recovered(self) -> None:
        """Obnovenie komunikácie sa zaloguje jedným informačným záznamom."""
        self.last_error = None
        if self._comm_failing:
            self._comm_failing = False
            LOGGER.info("ModbusNode [%s]: Modbus communication restored", self._entry_id[:8])

    # ------------------------------------------------------------------
    # Jeden pokus o komunikáciu
    # ------------------------------------------------------------------
    async def _modbus_single_attempt(
        self,
        device_id: int,
        command: int,
        address: int,
        count: int,
        attempt: int,
    ) -> dict:
        """Jeden pokus o Modbus komunikáciu."""
        try:
            if self.settings.modbus_connection_type == MODBUS_CONNECTION_EXISTING_NODE:
                return await self._existing_node_attempt(device_id, command, address, count)
            return await self._own_client_attempt(device_id, command, address, count, attempt)
        except Exception as e:  # noqa: BLE001 – akákoľvek chyba = neúspešný pokus
            self.error_code |= MODBUS_ERROR_UNKNOWN
            return self._fail(f"Exception in modbus_communication (attempt {attempt}): {e}")

    @staticmethod
    def _fail(error: str) -> dict:
        """Výsledok neúspešného pokusu."""
        return {'success': False, 'data': None, 'error': error}

    async def _existing_node_attempt(
        self,
        device_id: int,
        command: int,
        address: int,
        count: int,
    ) -> dict:
        """Zápis cez existujúci Modbus hub core integrácie Modbus.

        Používa výhradne verejné API – službu ``modbus.write_register``. Core integrácia
        nevracia výsledok zápisu, preto sa za úspech považuje vykonanie služby bez chyby
        (chybu samotnej Modbus komunikácie loguje core integrácia Modbus).
        """
        node_name = self.settings.modbus_node_name
        if not node_name:
            self.error_code |= MODBUS_ERROR_PORT_OPEN
            return self._fail("Modbus node name not configured")

        if not self.hass.services.has_service(MODBUS_DOMAIN, MODBUS_SERVICE_WRITE_REGISTER):
            self.error_code |= MODBUS_ERROR_PORT_OPEN
            return self._fail("Modbus integration not loaded")

        if command == MODBUS_CMD_WRITE_SINGLE:
            value = int(count)
        elif command == MODBUS_CMD_WRITE_MULTIPLE:
            # Služba modbus.write_register so ZOZNAMOM hodnôt posiela 0x10 (Write Multiple Registers)
            value = [int(v) for v in count]
        else:
            # Verejné API core integrácie Modbus neposkytuje čítanie registrov
            self.error_code |= MODBUS_ERROR_UNKNOWN
            return self._fail(f"Command {command} is not supported over a shared Modbus hub")

        try:
            await self.hass.services.async_call(
                MODBUS_DOMAIN,
                MODBUS_SERVICE_WRITE_REGISTER,
                {
                    "hub": node_name,
                    "slave": device_id,
                    "address": address,
                    "value": value,
                },
                blocking=True,
            )
        except KeyError:
            self.error_code |= MODBUS_ERROR_PORT_OPEN
            return self._fail(f"Modbus node '{node_name}' not found")
        except Exception as e:  # noqa: BLE001 – chyba služby = neúspešný zápis
            self.error_code |= MODBUS_ERROR_COMMUNICATION
            return self._fail(f"Modbus write via hub '{node_name}' failed: {e}")

        self.error_code = MODBUS_ERROR_NONE
        return {'success': True, 'data': None, 'error': None}

    async def _own_client_attempt(
        self,
        device_id: int,
        command: int,
        address: int,
        count: int,
        attempt: int,
    ) -> dict:
        """Komunikácia cez vlastného pymodbus klienta (USB / TCP / UDP)."""
        conn_type = self.settings.modbus_connection_type

        if not PYMODBUS_AVAILABLE:
            self.error_code |= MODBUS_ERROR_PORT_OPEN
            return self._fail("pymodbus library not available")

        current_params = {
            'type': conn_type,
            'port': str(self.settings.port) if self.settings.port else '',
            'baudrate': self.settings.baudrate if conn_type == MODBUS_CONNECTION_USB else None,
            'bytesize': self.settings.bytesize if conn_type == MODBUS_CONNECTION_USB else None,
            'stopbits': self.settings.stopbits if conn_type == MODBUS_CONNECTION_USB else None,
            'parity': self.settings.parity if conn_type == MODBUS_CONNECTION_USB else None,
            'host': self.settings.host if conn_type in (MODBUS_CONNECTION_TCP, MODBUS_CONNECTION_UDP) else None,
            'rtu_conversion': bool(self.settings.rtu_conversion) if conn_type in (MODBUS_CONNECTION_TCP, MODBUS_CONNECTION_UDP) else None,
            'timeout': self.settings.timeout,
        }

        if self._modbus_client_params != current_params:
            LOGGER.debug("ModbusNode [%s]: params changed, reconnecting", self._entry_id[:8])
            self.close_modbus_client()
            self._modbus_client_params = current_params

        # Vytvorenie klienta
        if self.modbus_client is None:
            # retries=0: pymodbus nesmie ten istý rámec opakovať sám (opakovania
            # spracúvali ten istý pokazený buffer a zahlcovali linku). Opakovanie
            # rieši _modbus_communication_unsafe – s novým klientom a čistým bufferom.
            if conn_type == MODBUS_CONNECTION_USB:
                self.modbus_client = ModbusSerialClient(
                    port=self.settings.port,
                    baudrate=self.settings.baudrate,
                    bytesize=self.settings.bytesize,
                    stopbits=self.settings.stopbits,
                    parity=self.settings.parity,
                    timeout=self.settings.timeout,
                    retries=0,
                )
            elif conn_type == MODBUS_CONNECTION_TCP:
                port = self._safe_port(self.settings.port, DEFAULT_MODBUS_TCP_PORT)
                self.modbus_client = ModbusTcpClient(
                    host=self.settings.host,
                    port=port,
                    timeout=self.settings.timeout,
                    retries=0,
                    **self._ip_framer_kwargs(),
                )
            elif conn_type == MODBUS_CONNECTION_UDP:
                port = self._safe_port(self.settings.port, DEFAULT_MODBUS_TCP_PORT)
                self.modbus_client = ModbusUdpClient(
                    host=self.settings.host,
                    port=port,
                    timeout=self.settings.timeout,
                    retries=0,
                    **self._ip_framer_kwargs(),
                )
            else:
                self.error_code |= MODBUS_ERROR_UNKNOWN
                return self._fail(f"Unknown connection type: {conn_type}")

        # Pripojenie
        if not self.modbus_client.connected:
            await self.hass.async_add_executor_job(self.modbus_client.connect)
            if self.modbus_client.connected:
                await self._async_connect_delay()

        if not self.modbus_client.connected:
            self.error_code |= MODBUS_ERROR_PORT_OPEN
            return self._fail(f"Failed to connect to Modbus device (attempt {attempt})")

        # Vykonanie príkazu
        try:
            if command == MODBUS_CMD_READ_HOLDING:
                response = await self.hass.async_add_executor_job(
                    self._call_client, "read_holding_registers", address, count, device_id
                )
            elif command == MODBUS_CMD_WRITE_SINGLE:
                LOGGER.debug(
                    "ModbusNode [%s]: write register addr=%d val=%d dev=%d (attempt %d)",
                    self._entry_id[:8], address, count, device_id, attempt,
                )
                response = await self.hass.async_add_executor_job(
                    self._call_client, "write_register", address, count, device_id
                )
            elif command == MODBUS_CMD_WRITE_MULTIPLE:
                values = [int(v) for v in count]
                LOGGER.debug(
                    "ModbusNode [%s]: write registers (0x10) addr=%d values=%s dev=%d (attempt %d)",
                    self._entry_id[:8], address, values, device_id, attempt,
                )
                response = await self.hass.async_add_executor_job(
                    self._call_client, "write_registers", address, values, device_id
                )
            else:
                self.error_code |= MODBUS_ERROR_UNKNOWN
                return self._fail(f"Unsupported command: {command}")
        except Exception as e:  # noqa: BLE001 – chyba pymodbus = neúspešný pokus
            self.error_code |= MODBUS_ERROR_COMMUNICATION
            return self._fail(f"Modbus call exception (attempt {attempt}): {e}")

        if response and not response.isError():
            self.error_code = MODBUS_ERROR_NONE
            return {'success': True, 'data': response, 'error': None}

        self.error_code |= MODBUS_ERROR_COMMUNICATION
        return self._fail(f"Modbus communication error (attempt {attempt}): {response}")

    # ------------------------------------------------------------------
    # Pomocné metódy
    # ------------------------------------------------------------------
    def _ip_framer_kwargs(self) -> dict:
        """Framer pre TCP/UDP klienta.

        RTU Conversion vypnutá → štandardný Modbus TCP/UDP (MBAP hlavička, predvolený framer).
        RTU Conversion zapnutá → RTU rámce (adresa + PDU + CRC) cez TCP/UDP, napr. pre
        sériovo-ethernetové prevodníky v transparentnom režime (RTU over TCP/UDP).
        """
        if not self.settings.rtu_conversion:
            return {}
        LOGGER.debug("ModbusNode [%s]: RTU conversion enabled (RTU framer over %s)",
                     self._entry_id[:8], self.settings.modbus_connection_type)
        return {"framer": FramerType.RTU}

    async def _async_connect_delay(self) -> None:
        """Počká `delay` sekúnd po otvorení spojenia pred prvou správou.

        Parameter existuje len pre USB (niektoré prevodníky/zariadenia potrebujú
        po otvorení portu čas na inicializáciu). Predvolená hodnota je 0.
        """
        if self.settings.modbus_connection_type != MODBUS_CONNECTION_USB:
            return
        try:
            delay = float(self.settings.delay)
        except (ValueError, TypeError):
            return
        if delay > 0:
            LOGGER.debug("ModbusNode [%s]: connected, waiting %.1f s before first message",
                         self._entry_id[:8], delay)
            await asyncio.sleep(delay)

    async def _async_message_wait(self) -> None:
        """Počká message_wait_millisecond po Modbus transakcii.

        Platí len pre vlastné pripojenie (USB / TCP / UDP). Pri zdieľanom
        Modbus nodu (existing_node) si pauzu medzi správami rieši HA Modbus hub sám.
        """
        if self.settings.modbus_connection_type == MODBUS_CONNECTION_EXISTING_NODE:
            return
        try:
            wait_ms = float(self.settings.message_wait_millisecond)
        except (ValueError, TypeError):
            return
        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000.0)

    def _flush_serial_input(self) -> None:
        """Vyprázdni prijímací buffer sériového portu (beží v executore)."""
        sock = getattr(self.modbus_client, "socket", None)
        if sock is None:
            return
        try:
            waiting = getattr(sock, "in_waiting", 0)
            if hasattr(sock, "reset_input_buffer"):
                sock.reset_input_buffer()
            if waiting:
                LOGGER.debug(
                    "ModbusNode [%s]: discarded %d stale byte(s) from serial input buffer",
                    self._entry_id[:8], waiting,
                )
        except Exception as err:  # noqa: BLE001 – flush je len poistka
            LOGGER.debug("ModbusNode [%s]: serial input flush failed: %s", self._entry_id[:8], err)

    def _call_client(self, method_name: str, address: int, value: int | list[int], device_id: int):
        """Call a sync pymodbus client method (runs in executor).

        manifest.json vyžaduje pymodbus >= 3.11.2, kde sa ID zariadenia odovzdáva
        ako keyword-only parameter ``device_id`` (a pri čítaní aj ``count``).
        """
        # Sériová linka (RTU): pred každým odoslaním zahodiť staré bajty v prijímacom bufferi.
        # RTU nemá v rámci dĺžku ani ID transakcie – oneskorená/čiastočná odpoveď z minulej
        # transakcie by posunula zarovnanie a všetky ďalšie odpovede by boli neplatné.
        if self.settings.modbus_connection_type == MODBUS_CONNECTION_USB:
            self._flush_serial_input()

        method = getattr(self.modbus_client, method_name)
        if method_name == "read_holding_registers":
            return method(address, count=value, device_id=device_id)
        return method(address, value, device_id=device_id)

    @staticmethod
    def _safe_port(value, default: int) -> int:
        """Konvertuje hodnotu portu na int."""
        try:
            return int(float(value))
        except (ValueError, TypeError):
            return default
