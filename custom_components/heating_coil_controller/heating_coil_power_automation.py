"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

heating_coil_power_automation.py

Modul pre automatické riadenie výkonu špirál na základe externých senzorov.
"""
from __future__ import annotations

import time
import logging

from .const import (
    POWER_CONTROL_STRATEGY_MANUAL,
    POWER_CONTROL_STRATEGY_1,
    POWER_CONTROL_STRATEGY_2,
    POWER_CONTROL_STRATEGY_SOLAR_SENSOR,
    POWER_CONTROL_STRATEGY_PV_POWER,
    POWER_CONTROL_STRATEGY_POWER_GRID,
    POWER_CONTROL_STRATEGY_BATTERY,
)

LOGGER = logging.getLogger(__name__)

_ON_STATES = ("on", "1", "true")


def is_on_state(value) -> bool:
    """Vyhodnotí stav ON/OFF entity (sensor, binary_sensor, input_boolean).

    Za zapnutý sa považuje "on", 1 (aj 1.0 alebo "1") a true (bez ohľadu na veľkosť
    písmen). Všetko ostatné (off, 0, false, None, ...) je vypnutý stav.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    text = str(value).strip().lower()
    if text in _ON_STATES:
        return True
    try:
        return float(text) == 1.0
    except ValueError:
        return False


class HeatingCoilPowerAutomation:
    """Trieda pre automatické riadenie výstupného výkonu špirály.

    Metóda power_automation() vracia hodnotu 0–100 (int), ktorá sa aplikuje
    na self.max_power v controlleri ako multiplikátor:
        effective_max_power = (max_power * power_automation_output) / 100
    """

    def __init__(self) -> None:
        # Aktuálny výstupný výkon automatizácie (0.0 – 100.0)
        self._current_output: float = 0.0

        # Časové značky posledného kroku rampy pre jednotlivé zdroje
        self._solar_last_ramp_time: float = 0.0
        self._pv_last_ramp_time: float = 0.0
        self._power_grid_last_ramp_time: float = 0.0
        self._battery_last_ramp_time: float = 0.0



        # Strategy 1 – vlastné predchádzajúce hodnoty pre detekciu rýchlych zmien
        self._prev_battery_power_s1: float | None = None
        self._prev_power_grid_value_s1: float | None = None

        # Strategy 1 – detekcia "zamrznutého" nabíjania batérie (BMS ochrana
        # zablokovala nabíjací prúd kvôli napätiu, hoci SOC<100 a nabíjanie
        # je stále povolené). Sleduje sa čas, odkedy battery_power zotrváva
        # v pásme blízko 0 W napriek tomu, že batéria by mala nabíjať.
        self._battery_stall_since: float | None = None
        self._battery_stall_active: bool = False

        # Indikátor aktívnej rampy a čas do ďalšieho kroku
        self._ramp_active: bool = False
        self._next_ramp_delay: float = 0.0

        # OPRAVA (30.9.) - "grace" perióda po probing kroku, viď použitie nižšie.
        self._probe_grace_until_ts: float = 0.0

    @property
    def ramp_active(self) -> bool:
        """Vráti True ak je rampa aktívna (current != target)."""
        return self._ramp_active

    @property
    def next_ramp_delay(self) -> float:
        """Vráti čas v sekundách do ďalšieho kroku rampy."""
        return self._next_ramp_delay

    @property
    def current_output(self) -> float:
        """Vráti aktuálnu internú hodnotu výstupu automatizácie."""
        return self._current_output

    @property
    def battery_stall_active(self) -> bool:
        """Vráti True ak je detegované zamrznuté nabíjanie batérie (Strategy 1)."""
        return self._battery_stall_active

    def sync_output(self, actual_output: float) -> None:
        """Synchronizuje interný _current_output na skutočný výstupný výkon.

        Volané po aplikácii total power limitu, aby rampa pri ďalšom
        cykle krokovala od skutočného výstupného výkonu, nie od internej
        hodnoty ktorá mohla byť orezaná limitom.

        Args:
            actual_output: skutočný výstupný výkon (0-100 %) po všetkých limitoch
        """
        if abs(self._current_output - actual_output) > 0.01:
            LOGGER.debug(
                "PowerAutomation sync: internal %.1f%% → actual %.1f%%",
                self._current_output, actual_output,
            )
            self._current_output = actual_output

    def reset(self) -> None:
        """Reset interného stavu automatizácie na východiskové hodnoty."""
        self._current_output = 0.0
        self._solar_last_ramp_time = 0.0
        self._pv_last_ramp_time = 0.0
        self._power_grid_last_ramp_time = 0.0
        self._battery_last_ramp_time = 0.0
        self._prev_battery_power_s1 = None
        self._prev_power_grid_value_s1 = None
        self._battery_stall_since = None
        self._battery_stall_active = False
        self._ramp_active = False
        self._next_ramp_delay = 0.0
        # OPRAVA (30.9.) - "grace" perióda po probing kroku, viď použitie nižšie.
        self._probe_grace_until_ts = 0.0

    def power_automation(self, settings) -> int:
        """Hlavná metóda automatického riadenia výkonu.

        Podľa zvolenej stratégie (power_control_strategy) riadi výstupný výkon.
        Podľa zvolenej stratégie sa vyberá zdroj riadenia výkonu.

        Args:
            settings: objekt Settings z HeatingCoilControllerInstance
                      obsahujúci všetky konfiguračné a runtime premenné.

        Returns:
            int: výstupný výkon automatizácie v rozsahu 0–100.
        """
        strategy = settings.power_control_strategy
        self._ramp_active = False
        self._next_ramp_delay = 0.0

        # ---------------------------------------------------------------
        # MANUAL – manuálne ovládanie
        # ---------------------------------------------------------------
        if strategy == POWER_CONTROL_STRATEGY_MANUAL:
            return 100

        # ---------------------------------------------------------------
        # Strategy 1 – synchrónne riadenie výkonu podľa 4 scenárov
        # Rytmus dáva tracked_entities_interval (bez asynchrónnych timerov).
        # Scenáre sa určujú podľa kombinácie EXPORT, POVOLENÉ NABÍJANIE a SOC.
        # Batéria má vždy vyššiu prioritu než grid.
        #
        # Scenár 1: EXPORT=OFF, NABÍJANIE=ON, SOC<100 → len batéria
        # Scenár 2: EXPORT=ON,  NABÍJANIE=ON, SOC<100 → batéria + grid (export→UP, import ignorovaný)
        # Scenár 3: EXPORT=OFF, NABÍJANIE=OFF/SOC=100 → batéria(DOWN) + grid(import→DOWN) + probing
        # Scenár 4: EXPORT=ON,  NABÍJANIE=OFF/SOC=100 → batéria(DOWN) + grid(oba smery)
        # ---------------------------------------------------------------
        if strategy == POWER_CONTROL_STRATEGY_1:

            # Bezpečný fallback: ak niektorá povinná vstupná entita nie je dostupná
            # (napr. tesne po štarte/reloade), výkon musí ísť na 0 %, nie na 100 %.
            # Plný výkon bez znalosti reálnych podmienok (najmä pri nulovom/nízkom FV
            # výkone) by zbytočne vybíjal batériu alebo dovážal zo siete.
            if not settings.strategy_1_grid_export_status_entity_available:
                LOGGER.debug("STRATEGY 1: grid export status entity unavailable → output 0%%")  # nedostupný senzor už zalogoval controller (raz)
                self._current_output = 0.0
                return 0
            if not settings.strategy_1_battery_power_entity_available:
                LOGGER.debug("STRATEGY 1: battery power entity unavailable → output 0%%")  # nedostupný senzor už zalogoval controller (raz)
                self._current_output = 0.0
                return 0
            if not settings.strategy_1_power_grid_entity_available:
                LOGGER.debug("STRATEGY 1: power grid entity unavailable → output 0%%")  # nedostupný senzor už zalogoval controller (raz)
                self._current_output = 0.0
                return 0
            if not settings.strategy_1_battery_charging_enablement_state_available:
                LOGGER.debug("STRATEGY 1: battery charging enablement state unavailable → output 0%%")  # nedostupný senzor už zalogoval controller (raz)
                self._current_output = 0.0
                return 0
            if not settings.strategy_1_battery_state_of_charge_available:
                LOGGER.debug("STRATEGY 1: battery state of charge unavailable → output 0%%")  # nedostupný senzor už zalogoval controller (raz)
                self._current_output = 0.0
                return 0

            # Čítanie hodnôt
            grid_export_status = settings.strategy_1_grid_export_status_value
            battery_charging_enabled = settings.strategy_1_battery_charging_enablement_state_value
            battery_soc = settings.strategy_1_battery_state_of_charge_value

            # (param) Aktualny vykon na baterii [W]
            battery_power = settings.strategy_1_battery_power_value_w
            # (param)
            battery_dead_zone = settings.strategy_1_battery_power_dead_zone_w
            # (param) Mŕtva zóna batérie pre scenár 3/4 (batéria sa nenabíja - SOC=100%
            # alebo nabíjanie vypnuté). Plne nabitá batéria bežne krátkodobo vybíja
            # (vlastná spotreba / BMS vyrovnávanie) - bez tejto širšej zóny by tieto
            # drobné výkyvy spúšťali ramp DOWN a (kvôli priorite batérie) blokovali
            # aj legitímny ramp UP od gridu, hoci FV výkon je nezmenený.
            battery_dead_zone_idle = settings.strategy_1_battery_power_dead_zone_idle_w
            # (internal variable) battery_max_power [W] = (param) Maximálny nabíjací prúd batérie [A] * (param) Napätie batérie [V]
            # ak je jedna zo vstupnych entit nedostupna, tak battery_max_power = -1
            battery_max_power = settings.strategy_1_battery_max_power_w
            # Offset na baterii (to je vlastne len maximalny limit, realny offset je nizssi a vypocitava sa z (U * I) - dead zone
            configured_battery_offset = settings.strategy_1_battery_power_offset_w
            
            # Vypocet Battery Offset, ktory je pouzity v algoritme
            # OPRAVA ZNAMIENKA (2x nahodne stratena - viz historia): "Offset batérie" sa v UI
            # teraz zadava VZDY ako kladne cislo (magnituda), smer nabijania (zaporne znamienko)
            # je pevne dany interne, bez ohladu na to, ci je ulozena hodnota kladna (nove zadanie)
            # alebo zaporna (stare ulozene konfiguracie spred tejto zmeny) - abs() pokryva oba pripady.
            # battery_max_power je vzdy KLADNA magnituda (prud * napatie).
            # Ak su vstupne entity (prud a napatie na baterii) dostupne a (maximalny limit vykonu na baterii {napr. 1600W} - mrtva zona {200W}) je mensi, nez pozadovana magnituda offsetu {1000W} tak batery offset magnitude = {1400W} vypocitana hodnota
            # v opacnom pripade bude batery offset magnitude = {1000W} nastavena hodnota
            # OPRAVA (29.9.): odpočítavala sa CELÁ battery_dead_zone, a okolo takto zníženého
            # cieľa sa navyše stavala ešte ± polovica mŕtvej zóny. Horná hranica zóny tak
            # končila 1,5x mŕtva zóna POD skutočným stropom (battery_max_power), namiesto
            # presne na ňom. Keď batéria nabíja na svojom hardvérovom strope (bežné najmä pri
            # nízkom nabíjacom prúde), reálna hodnota túto hranicu takmer vždy prekročila →
            # algoritmus to vyhodnotil ako "batéria nabíja viac než smie" a trvalo kradol
            # výkon v prospech špirály (UP), aj keď mala batéria nabíjať naplno.
            # Odpočítaním len polovice mŕtvej zóny bude horná hranica zóny presne na
            # battery_max_power, takže nabíjanie na strope zostane v rámci/na okraji zóny.
            #
            # OPRAVA (30.9.) - poistka proti zápornej magnitúde: ak je battery_max_power
            # veľmi malé alebo 0 (napr. tesne po reštarte, kým sa nový "obmedzovač
            # nabíjacieho prúdu" ešte nestihol prvýkrát naplniť reálnou hodnotou z meniča -
            # dovtedy vracia platnú hodnotu 0, nie "unavailable"), orezaná hodnota
            # (battery_max_power - dead_zone/2) vyjde ZÁPORNÁ. Priradenie takejto zápornej
            # magnitúdy do battery_offset_magnitude a následné battery_offset = -magnitude
            # preklopí znamienko offsetu z veľkého záporného (cieľ nabíjania) na malé
            # kladné (blízko 0) - mŕtva zóna sa tak ocitne tesne okolo 0 W namiesto
            # hlboko v zápornej oblasti, a AKÉKOĽVEK nabíjanie (čo i len náznak) sa potom
            # vyhodnotí ako "nabíja sa viac než cieľ" → trvalý falošný UP signál pre
            # špirálu (pozorované 30.9. ráno - skok 2,6kW -> 13,4kW pri štarte nabíjania).
            # Orezanú hodnotu preto použijeme len vtedy, keď vyjde v rozumnom (nezápornom)
            # rozsahu; inak (tak ako pri nedostupnosti, battery_max_power<=-1) padneme na
            # plnú nakonfigurovanú hodnotu - bezpečnejšie zlyhanie (skôr DOWN/pokoj, nie
            # prudký skok nahor).
            desired_battery_offset_magnitude = abs(configured_battery_offset)
            capped_battery_offset_magnitude = battery_max_power - (battery_dead_zone / 2)
            if (battery_max_power > -1) and (0 <= capped_battery_offset_magnitude < desired_battery_offset_magnitude):
                battery_offset_magnitude = capped_battery_offset_magnitude
            else:
                battery_offset_magnitude = desired_battery_offset_magnitude
            battery_offset = -battery_offset_magnitude


            LOGGER.debug(
                "BATTERY OFFSET: battery_power=%.1f, battery_dead_zone=%.1f, configured_battery_offset=%.1f, battery_max_power=%.1f, battery_offset=%.1f",
                battery_power, battery_dead_zone, configured_battery_offset, battery_max_power, battery_offset
            )



            power_grid_value = settings.strategy_1_power_grid_value_w
            power_grid_dead_zone = settings.strategy_1_power_grid_dead_zone_w
            if settings.only_use_power_above_export_limit:
                power_grid_offset = settings.strategy_1_power_grid_offset_export_limit_w
            else:
                power_grid_offset = settings.strategy_1_power_grid_offset_w
            grid_upper = power_grid_offset + (power_grid_dead_zone / 2)
            grid_lower = power_grid_offset - (power_grid_dead_zone / 2)

            coil_power_w = settings.heating_coil_power * 1000  # kW → W

            # Určenie scenára
            battery_is_charging = (
                is_on_state(battery_charging_enabled) and battery_soc < 100
            )
            export_on = is_on_state(grid_export_status)

            # --- Detekcia zamrznutého nabíjania batérie (BMS ochrana) ---
            # Ak je nabíjanie povolené a SOC<100 (battery_is_charging=True), ale
            # battery_power zotrváva v pásme blízko 0 W (batéria reálne nič
            # nepriberá – BMS interne zablokoval nabíjací prúd kvôli napätiu),
            # dlhšie než stall_duration_s, vyhlásiť nabíjanie za dočasne
            # zablokované. Kým je tento stav aktívny, správame sa pre výber
            # scenára tak, akoby battery_is_charging=False (rovnako, ako keď
            # užívateľ nabíjanie ručne vypne) – grid/probing prevezme riadenie
            # namiesto zbytočného čakania na batériu.
            stall_threshold = settings.strategy_1_battery_stall_threshold_w
            stall_duration = settings.strategy_1_battery_stall_duration_s
            now_ts = time.time()

            if battery_is_charging and abs(battery_power) <= stall_threshold:
                if self._battery_stall_since is None:
                    self._battery_stall_since = now_ts
                elif not self._battery_stall_active and (now_ts - self._battery_stall_since) >= stall_duration:
                    self._battery_stall_active = True
                    LOGGER.warning(
                        "PowerAutomation STRATEGY 1: battery charge STALL detected "
                        "(battery=%.0fW within ±%dW for >=%ds, SOC=%.0f%%, charging=%s) – "
                        "ignoring battery for scenario selection until it resumes",
                        battery_power, stall_threshold, stall_duration, battery_soc, battery_charging_enabled,
                    )
            else:
                if self._battery_stall_active:
                    LOGGER.info(
                        "PowerAutomation STRATEGY 1: battery charge stall CLEARED "
                        "(battery=%.0fW, SOC=%.0f%%, charging=%s)",
                        battery_power, battery_soc, battery_charging_enabled,
                    )
                self._battery_stall_since = None
                self._battery_stall_active = False

            if self._battery_stall_active:
                battery_is_charging = False

            if battery_is_charging and not export_on:
                scenario = 1
            elif battery_is_charging and export_on:
                scenario = 2
            elif not battery_is_charging and not export_on:
                scenario = 3
            else:
                scenario = 4

            # Mŕtva zóna batérie: keď sa batéria nenabíja (Scenár 3, 4), offset sa ignoruje
            # (centrum mŕtvej zóny je 0W, nie nakonfigurovaný offset), a namiesto
            # battery_dead_zone (dead-zone pre aktívne nabíjanie) sa použije samostatná,
            # zvyčajne širšia battery_dead_zone_idle – plne nabitá batéria bežne krátkodobo
            # vybíja (vlastná spotreba/BMS), a úzka zóna by tieto výkyvy vyhodnocovala ako
            # DOWN signál, ktorý má (kvôli priorite batérie) prednosť pred legitímnym UP
            # signálom od gridu.
            # Spodná hranica môže byť záporná – pri nenabíjaní batéria nikdy nedosiahne
            # záporné hodnoty, takže ramp UP sa z dolnej hranice nespustí.
            effective_battery_offset = battery_offset if battery_is_charging else 0
            effective_battery_dead_zone = battery_dead_zone if battery_is_charging else battery_dead_zone_idle
            battery_upper = effective_battery_offset + (effective_battery_dead_zone / 2)
            battery_lower = effective_battery_offset - (effective_battery_dead_zone / 2)

            LOGGER.debug(
                "PowerAutomation STRATEGY 1 scenario=%d: export=%s, charging=%s, SOC=%.0f%%, "
                "grid=%dW [%.0f..%.0f], battery=%dW [%.0f..%.0f]",
                scenario, grid_export_status, battery_charging_enabled, battery_soc,
                power_grid_value, grid_lower, grid_upper,
                battery_power, battery_lower, battery_upper,
            )

            # Povolené smery podľa scenára
            battery_ramp_up_allowed = battery_is_charging  # Scenáre 1 & 2
            battery_ramp_down_allowed = True               # Všetky scenáre

            if scenario == 1:
                # Len batéria, grid ignorovaný (export je vypnutý)
                grid_ramp_up_allowed = False
                grid_ramp_down_allowed = False
                # OPRAVA (30.9.): probing zapnuté aj tu. Pôvodne bolo vypnuté s úvahou
                # "batéria aktívne nabíja, UP rieši battery_delta, probing netreba" - to
                # ale platí len pokiaľ je nabíjanie limitované DOPYTOM (batéria by pri
                # dostatku FV nabíjala rýchlejšie). V praxi je nabíjací výkon často
                # limitovaný ZHORA (BMS/interný limiter v meniči, viď battery_max_power),
                # takže akonáhle batéria dosiahne svoj (správne orezaný) cieľ, zostane
                # v mŕtvej zóne bez ohľadu na to, koľko ďalšieho FV prebytku je k
                # dispozícii - a keďže export je vypnutý (grid úplne ignorovaný), nemá
                # to inak ako zistiť. Špirála potom zamrzne na poslednej hodnote a
                # prebytok FV sa stratí (menič ho pravdepodobne orezáva).
                # Probing (pomalý krok nahor v mŕtvej zóne) toto rieši a je bezpečné:
                # ak by "ukradol" výkon, ktorý batéria potrebuje, jej nabíjací výkon
                # klesne pod cieľ → battery_delta prevezme kontrolu (ramp DOWN, s
                # prioritou pred probingom, keďže sa vyhodnocuje skôr).
                probing_enabled = True
            elif scenario == 2:
                # Batéria + grid (export → UP; DOWN len v režime "only_use_power_above_export_limit")
                # ZMENA (6.10.) - v režime "použiť len výkon nad exportným limitom" je cieľom
                # držať export na offsete (napr. 9700 W). Ak batéria nabíja na svojom strope
                # (v mŕtvej zóne) a export klesne pod pásmo, žiadny iný signál špirálu nezníži,
                # takže grid DOWN musí byť povolený. Mimo tohto režimu ostáva správanie
                # nezmenené (import ignorovaný).
                grid_ramp_up_allowed = True
                grid_ramp_down_allowed = bool(settings.only_use_power_above_export_limit)
                probing_enabled = False  # Export aj batéria dávajú dostatok signálu – probing zbytočný
            elif scenario == 3:
                # Batéria(DOWN) + grid(oba smery) + probing v kľudovom stave
                # "Export status" entita je len informačná pre voľbu scenára (napr. rozhoduje
                # o priorite batérie), ale NEBLOKUJE ramp UP – ten sa vždy riadi podľa reálne
                # nameranej hodnoty na elektromeri. Ak elektromer ukazuje export/prebytok,
                # špirála má naň reagovať bez ohľadu na to, či "export status" hlási on/off
                # (tento flag môže mať vlastnú zotrvačnosť/hysterézu nezávislú od skutočného toku).
                # Probing zostáva ako záloha pre prípad, že FV výkon je umelo obmedzený
                # (menič nemá dopyt = neprodukuje navyše), takže elektromer/batéria nedávajú
                # žiadny signál vôbec (obe v mŕtvej zóne).
                grid_ramp_up_allowed = True
                grid_ramp_down_allowed = True
                probing_enabled = True
            else:  # scenario 4
                # Batéria(DOWN) + grid(oba smery)
                # OPRAVA (30.9.): probing zapnuté aj tu, z rovnakého dôvodu ako v Scenári 1.
                # Pôvodná úvaha "export je ON, grid sám určí smer, probing zbytočný" platí
                # len pokiaľ grid signál skutočne odráža všetok dostupný FV prebytok. V praxi
                # menič prispôsobuje výrobu aktuálnemu dopytu (špirála + export cieľ) - ak
                # dopyt chýba, menič jednoducho nevyrobí navyše, takže grid sa ustáli presne
                # v mŕtvej zóne (na exportnom cieli) a battery_delta aj grid_delta sú None,
                # hoci menič môže mať ešte rezervu, ktorú nemá ako "vedieť" ponúknuť bez toho,
                # aby ju niekto vyžiadal (pozorované 30.9. - export sa ustálil presne na
                # nastavenom limite 9,7kW, špirála zamrzla na ~2,2kW).
                # Probing (pomalý krok UP v mŕtvej zóne) toto rieši rovnako bezpečne ako v
                # Scenári 1: ak menič rezervu nemá, export klesne pod dolnú hranicu mŕtvej
                # zóny → grid_delta v ďalšom cykle vráti DOWN signál s prioritou pred
                # probingom (vyhodnocuje sa skôr), takže sa to okamžite vráti späť.
                grid_ramp_up_allowed = True
                grid_ramp_down_allowed = True
                probing_enabled = True

            # OPRAVA (30.9.) - preventívne zrýchlenie reakcie tesne pred úplným nabitím
            # batérie: nabíjací prúd môže pri priblížení k 100% SOC klesnúť na 0 SKOKOVO,
            # nie postupne (pozorované 30.9. o 13:58 - z 4A rovno na 0A v priebehu
            # jedného cyklu). Bežný pomalý krok (1 %) by nestihol uvoľnenú kapacitu
            # prevziať dosť rýchlo, a keďže v tejto chvíli je (v Scenári 1) export
            # vypnutý, menič medzitým sám seba pritlmí (curtailment), lebo nemá kam
            # s prebytkom ísť - následne trvá rádovo minúty, kým sa výroba spamätá.
            # Tesne pred plným nabitím preto dočasne znížime prah pre "rýchly" krok
            # batérie, aby aj menšia odchýlka (nie až veľký deficit) spustila hneď
            # väčší (rýchly, 15 %) krok namiesto pomalého (1 %) - špirála tak stihne
            # prevziať uvoľňujúcu sa kapacitu skôr, než ju menič začne škrtiť.
            NEAR_FULL_SOC_THRESHOLD = 97.0
            NEAR_FULL_FAST_THRESHOLD_W = 300.0
            battery_near_full = battery_is_charging and battery_soc >= NEAR_FULL_SOC_THRESHOLD
            battery_ramp_up_fast_threshold_override = (
                min(settings.strategy_1_battery_ramp_up_fast_threshold, NEAR_FULL_FAST_THRESHOLD_W)
                if battery_near_full else None
            )
            if battery_near_full:
                LOGGER.debug(
                    "PowerAutomation STRATEGY 1: battéria takmer plná (SOC=%.0f%%) - "
                    "znížený prah pre rýchly UP krok na %.0fW",
                    battery_soc, battery_ramp_up_fast_threshold_override,
                )

            # OPRAVA (30.9.) - "grace" perióda po probing kroku: probing urobí malý
            # krok UP v mŕtvej zóne, ale menič potrebuje na zvýšený odber zareagovať
            # zvýšením výroby rádovo sekundy až minúty (nie okamžite). Keďže náš
            # cyklus je len 3 s, elektromer/batéria ešte pred touto reakciou ukážu
            # mierny deficit, čo bez tejto poistky vyvolá v ĎALŠOM cykle okamžitú
            # pomalú DOWN korekciu, ktorá probe takmer úplne zruší - výsledkom je
            # "pílenie" hore-dole s minimálnym čistým postupom (pozorované 30.9.
            # 14:05-14:31 - špirála sa za 26 minút posunula len z 8,9 % na 34,4 %,
            # hoci reálna výroba medzitým rástla oveľa rýchlejšie). Po probing kroku
            # preto na krátky čas potlačíme len POMALÚ DOWN korekciu (nie rýchlu/
            # núdzovú - tá pri skutočnom veľkom deficite zareaguje vždy okamžite),
            # aby mal menič šancu na nový odber zareagovať skôr, než probe
            # vyhodnotíme ako neúspešný.
            #
            # OPRAVA (1.10.) - skrátené z 20.0 na 6.0 s. Analýzou dát po oprave
            # "jednorazovej" grace (viď OPRAVU vyššie pri probing bloku) sa
            # ukázalo, že reálna reakcia meniča je takmer okamžitá (do 1 cyklu),
            # nie rádovo desiatky sekúnd, ako sa pôvodne predpokladalo (pôvodný
            # odhad bol skreslený práve donekonečna sa predlžujúcou grace
            # periódou). Pri 20 s oknie (~6-7 cyklov po 3 s) tak probing stihol
            # navŕšiť výkon o ďalších 12-14 percentuálnych bodov predtým, než sa
            # k slovu dostala korekcia - presne zodpovedá pozorovanej amplitúde
            # oscilácie ~2500 W (1.10., export 7500 W). Kratšie okno (6 s = 2
            # cykly) stále dáva meniču primeraný priestor na reakciu, ale
            # obmedzí počet "naslepo" nahromadených probe krokov.
            PROBE_GRACE_SECONDS = 6.0
            probe_grace_active = now_ts < self._probe_grace_until_ts

            # OPRAVA (30.9., popoludní) - "grace" potlačenie DOWN korekcie sa
            # zámerne NEAPLIKUJE na batériu, len na grid (pozri suppress_slow_down
            # nižšie pri _strategy_1_grid_delta). Batéria je okamžitý, reálny
            # signál o fyzickom odbere - žiadne "čakanie, kým menič zareaguje" tu
            # nedáva zmysel a je nebezpečné. Bez tejto opravy sa stalo, že probing
            # krok obnovil grace periódu, tá potlačila (falošné) "žiadny signál"
            # z batérie hoci reálne vybíjala (245→1968 W, pod prahom pre rýchlu
            # korekciu 2000 W), čo umožnilo ĎALŠIEMU probing kroku okamžite znova
            # obnoviť grace periódu - špirála tak rástla donekonečna a zbytočne
            # vybíjala batériu (pozorované 30.9. 15:09-15:10 - vybíjanie vystúpalo
            # až na 4,85 kW, kým konečne zasiahla rýchla korekcia).
            battery_delta = self._strategy_1_battery_delta(
                battery_power=battery_power,
                upper=battery_upper,
                lower=battery_lower,
                ramp_up_allowed=battery_ramp_up_allowed,
                ramp_down_allowed=battery_ramp_down_allowed,
                coil_power_w=coil_power_w,
                settings=settings,
                ramp_up_fast_threshold_override=battery_ramp_up_fast_threshold_override,
            )

            # Výpočet príspevku gridu
            grid_delta = self._strategy_1_grid_delta(
                power_grid_value=power_grid_value,
                upper=grid_upper,
                lower=grid_lower,
                ramp_up_allowed=grid_ramp_up_allowed,
                ramp_down_allowed=grid_ramp_down_allowed,
                coil_power_w=coil_power_w,
                settings=settings,
                suppress_slow_down=probe_grace_active,
            )

            # Priorita batérie: ak batéria žiada ramp DOWN a grid žiada ramp UP → ignorovať grid
            if (battery_delta is not None and battery_delta < 0
                    and grid_delta is not None and grid_delta > 0):
                LOGGER.debug(
                    "PowerAutomation STRATEGY 1 priority: battery DOWN (%.1f) vs grid UP (%.1f) → ignoring grid",
                    battery_delta, grid_delta,
                )
                grid_delta = None

            # Kombinácia príspevkov
            delta = 0.0
            if battery_delta is not None:
                delta += battery_delta
            if grid_delta is not None:
                delta += grid_delta

            # Clamp: výsledný krok nesmie presiahnuť najväčší jednotlivý príspevok
            max_contribution = max(
                abs(battery_delta) if battery_delta is not None else 0.0,
                abs(grid_delta) if grid_delta is not None else 0.0,
            )
            if max_contribution > 0 and abs(delta) > max_contribution:
                clamped = max_contribution if delta > 0 else -max_contribution
                LOGGER.debug(
                    "PowerAutomation STRATEGY 1 delta clamped: %.1f → %.1f",
                    delta, clamped,
                )
                delta = clamped

            # Probing (Scenár 3): oba zdroje v mŕtvej zóne → pomalý krok nahor
            if probing_enabled and battery_delta is None and grid_delta is None and delta == 0.0:
                probe_step = float(settings.strategy_1_ramp_up_slow_power_step)
                if probe_step > 0:
                    delta = probe_step
                    # OPRAVA (1.10.) - grace sa nastavuje (predlžuje) LEN ak ešte nie je
                    # aktívna, nie pri každom úspešnom probe kroku. Pôvodné priebežné
                    # obnovovanie umožňovalo, aby sa reálny (pomalý, pod rýchlym prahom)
                    # deficit od gridu donekonečna maskoval ako "žiadny signál" - každý
                    # probe krok potlačil POMALÚ DOWN korekciu A ZÁROVEŇ znova predĺžil
                    # grace o ďalších 20 s, takže sa korekcia nikdy nedostala k slovu a
                    # špirála stúpala ďalej, kým sa deficit nenahromadil natoľko, že
                    # prerazil až RÝCHLY prah (pozorované 1.10. pri 7500 W - plynulé
                    # stúpanie 15-20 cyklov, potom prudký pád o 10-20 b., opakovane).
                    # Obmedzením na jedno pevné 20s okno na sériu sa POMALÁ korekcia
                    # dostane k slovu oveľa skôr, kým je deficit ešte malý.
                    if not probe_grace_active:
                        self._probe_grace_until_ts = now_ts + PROBE_GRACE_SECONDS
                    LOGGER.debug(
                        "PowerAutomation STRATEGY 1 probing: slow step UP %.1f%%, "
                        "grace do %.0fs (already_active=%s)",
                        probe_step, PROBE_GRACE_SECONDS, probe_grace_active,
                    )

            if delta != 0.0:
                new_output = max(0.0, min(100.0, self._current_output + delta))
                LOGGER.debug(
                    "PowerAutomation STRATEGY 1 result: %.1f%% → %.1f%% (delta=%.1f, battery=%s, grid=%s, scenario=%d)",
                    self._current_output, new_output, delta, battery_delta, grid_delta, scenario,
                )
                self._current_output = new_output

            result = max(0, min(100, int(round(self._current_output))))
            return result


        # ---------------------------------------------------------------
        # Strategy 2 – Grid + Solar (bez batérie)
        #
        # Scenáre podľa stavu exportu:
        # Scenár A: EXPORT=OFF → len grid (import → DOWN) + probing
        # Scenár B: EXPORT=ON  → grid (export → UP, import → DOWN) + probing
        #
        # Solar sensor slúži len ako rýchly DROP detektor (fast ramp down
        # pri prudkom poklese slnečného žiarenia), rovnako ako v Strategy 1.
        # ---------------------------------------------------------------
        if strategy == POWER_CONTROL_STRATEGY_2:

            # Bezpečný fallback (rovnako ako Strategy 1): ak povinná vstupná entita
            # nie je dostupná (napr. tesne po štarte/reloade alebo pri výpadku meniča),
            # výkon musí ísť na 0 %, nie na 100 % – plný výkon bez znalosti reálnych
            # podmienok by zbytočne dovážal zo siete.
            if not settings.strategy_2_grid_export_status_entity_available:
                LOGGER.debug("STRATEGY 2: grid export status entity unavailable → output 0%%")  # nedostupný senzor už zalogoval controller (raz)
                self._current_output = 0.0
                return 0
            if not settings.strategy_2_power_grid_entity_available:
                LOGGER.debug("STRATEGY 2: power grid entity unavailable → output 0%%")  # nedostupný senzor už zalogoval controller (raz)
                self._current_output = 0.0
                return 0

            grid_export_status = settings.strategy_2_grid_export_status_value
            export_on = is_on_state(grid_export_status)

            power_grid_value = settings.strategy_2_power_grid_value_w
            power_grid_dead_zone = settings.strategy_2_power_grid_dead_zone_w
            if settings.only_use_power_above_export_limit:
                power_grid_offset = settings.strategy_2_power_grid_offset_export_limit_w
            else:
                power_grid_offset = settings.strategy_2_power_grid_offset_w
            grid_upper = power_grid_offset + (power_grid_dead_zone / 2)
            grid_lower = power_grid_offset - (power_grid_dead_zone / 2)

            coil_power_w = settings.heating_coil_power * 1000

            if not export_on:
                scenario = "A"   # Export OFF – len import → DOWN + probing
                # Probing má zmysel: export je OFF, jedinou cestou ako zistiť
                # dostupný výkon FV je postupné krokovanie nahor
                grid_ramp_up_allowed = False
                grid_ramp_down_allowed = True
                probing_enabled = True
            else:
                scenario = "B"   # Export ON – oba smery, probing zbytočný
                grid_ramp_up_allowed = True
                grid_ramp_down_allowed = True
                probing_enabled = False

            LOGGER.debug(
                "PowerAutomation STRATEGY 2 scenario=%s: export=%s, "
                "grid=%dW [%.0f..%.0f]",
                scenario, grid_export_status,
                power_grid_value, grid_lower, grid_upper,
            )

            # Výpočet príspevku gridu (vlastná helper metóda pre Strategy 2)
            grid_delta = self._strategy_2_grid_delta(
                power_grid_value=power_grid_value,
                upper=grid_upper,
                lower=grid_lower,
                ramp_up_allowed=grid_ramp_up_allowed,
                ramp_down_allowed=grid_ramp_down_allowed,
                coil_power_w=coil_power_w,
                settings=settings,
            )

            delta = 0.0
            if grid_delta is not None:
                delta = grid_delta

            # Probing: grid v mŕtvej zóne → pomalý krok nahor (len v Scenári A)
            if probing_enabled and grid_delta is None and delta == 0.0:
                probe_step = float(settings.strategy_2_ramp_up_slow_power_step)
                if probe_step > 0:
                    delta = probe_step
                    LOGGER.debug(
                        "PowerAutomation STRATEGY 2 probing: slow step UP %.1f%%",
                        probe_step,
                    )

            if delta != 0.0:
                new_output = max(0.0, min(100.0, self._current_output + delta))
                LOGGER.debug(
                    "PowerAutomation STRATEGY 2 result: %.1f%% → %.1f%% (delta=%.1f, grid=%s, scenario=%s)",
                    self._current_output, new_output, delta, grid_delta, scenario,
                )
                self._current_output = new_output

            result = max(0, min(100, int(round(self._current_output))))
            return result


        # ---------------------------------------------------------------
        # Solar sensor
        # ---------------------------------------------------------------
        if strategy == POWER_CONTROL_STRATEGY_SOLAR_SENSOR:
            if not settings.solar_sensor_entity_available:
                return 100
            attenuation = settings.solar_sensor_attenuation
            solar_percent = settings.solar_radiation_value_percent
            target = (100 - attenuation) + (attenuation * solar_percent / 100)
            target = max(0.0, min(100.0, target))
            self._current_output = self._process_solar_ramp(
                target=target,
                current_output=self._current_output,
                ramp_up_step=settings.solar_sensor_ramp_up_power_step,
                ramp_up_cycle=settings.solar_sensor_ramp_up_power_cycle,
                ramp_down_step=settings.solar_sensor_ramp_down_power_step,
                ramp_down_cycle=settings.solar_sensor_ramp_down_power_cycle,
            )
            LOGGER.debug(
                "PowerAutomation solar: solar=%.1f%%, attenuation=%d, target=%.1f%%, output=%.1f%%",
                solar_percent, attenuation, target, self._current_output,
            )
            if abs(self._current_output - target) > 0.01:
                if target > self._current_output and settings.solar_sensor_ramp_up_power_step > 0:
                    self._set_ramp_delay(settings.solar_sensor_ramp_up_power_cycle)
                elif target < self._current_output and settings.solar_sensor_ramp_down_power_step > 0:
                    self._set_ramp_delay(settings.solar_sensor_ramp_down_power_cycle)

            result = max(0, min(100, int(round(self._current_output))))
            return result

        # ---------------------------------------------------------------
        # PV power
        # ---------------------------------------------------------------
        if strategy == POWER_CONTROL_STRATEGY_PV_POWER:
            if not settings.pv_power_entity_available:
                return 100
            attenuation = settings.pv_power_ratio
            pv_percent = settings.pv_power_max_power_percent
            target = pv_percent * attenuation / 100
            target = max(0.0, min(100.0, target))
            self._current_output = self._process_pv_power_ramp(
                target=target,
                current_output=self._current_output,
                ramp_up_step=settings.pv_power_ramp_up_power_step,
                ramp_up_cycle=settings.pv_power_ramp_up_power_cycle,
                ramp_down_step=settings.pv_power_ramp_down_power_step,
                ramp_down_cycle=settings.pv_power_ramp_down_power_cycle,
            )
            LOGGER.debug(
                "PowerAutomation pv: pv=%.1f%%, ratio=%d, target=%.1f%%, output=%.1f%%",
                pv_percent, attenuation, target, self._current_output,
            )
            if abs(self._current_output - target) > 0.01:
                if target > self._current_output and settings.pv_power_ramp_up_power_step > 0:
                    self._set_ramp_delay(settings.pv_power_ramp_up_power_cycle)
                elif target < self._current_output and settings.pv_power_ramp_down_power_step > 0:
                    self._set_ramp_delay(settings.pv_power_ramp_down_power_cycle)

            result = max(0, min(100, int(round(self._current_output))))
            return result

        # ---------------------------------------------------------------
        # Power grid – balancovanie prietoku na elektromeri
        # ---------------------------------------------------------------
        if strategy == POWER_CONTROL_STRATEGY_POWER_GRID:
            if not settings.power_grid_entity_available:
                return 100
            grid_w = settings.power_grid_value_w
            dead_zone = settings.power_grid_dead_zone_w
            if settings.only_use_power_above_export_limit:
                offset = settings.power_grid_offset_export_limit_w
            else:
                offset = settings.power_grid_offset_w
            upper_threshold = offset + (dead_zone / 2)
            lower_threshold = offset - (dead_zone / 2)
            self._current_output = self._process_power_grid_ramp(
                grid_value_w=grid_w,
                upper_threshold=upper_threshold,
                lower_threshold=lower_threshold,
                current_output=self._current_output,
                ramp_up_step=settings.power_grid_ramp_up_power_step,
                ramp_up_cycle=settings.power_grid_ramp_up_power_cycle,
                ramp_down_step=settings.power_grid_ramp_down_power_step,
                ramp_down_cycle=settings.power_grid_ramp_down_power_cycle,
            )
            LOGGER.debug(
                "PowerAutomation grid: grid_w=%.1f, zone=[%.0f..%.0f], output=%.1f%%",
                grid_w, lower_threshold, upper_threshold, self._current_output,
            )
            if grid_w > upper_threshold and settings.power_grid_ramp_up_power_step > 0 and self._current_output < 100:
                self._set_ramp_delay(settings.power_grid_ramp_up_power_cycle)
            elif grid_w < lower_threshold and settings.power_grid_ramp_down_power_step > 0 and self._current_output > 0:
                self._set_ramp_delay(settings.power_grid_ramp_down_power_cycle)

            result = max(0, min(100, int(round(self._current_output))))
            return result

        # ---------------------------------------------------------------
        # Battery power
        # ---------------------------------------------------------------
        # ---------------------------------------------------------------
        # Battery power – obrátená logika oproti power_grid
        # Nabíjanie (kladná hodnota) → znížiť výkon špirály (batéria potrebuje energiu)
        # Vybíjanie (záporná hodnota) → zvýšiť výkon špirály (batéria dodáva energiu)
        # ---------------------------------------------------------------
        if strategy == POWER_CONTROL_STRATEGY_BATTERY:
            if not settings.battery_power_entity_available:
                return 100
            battery_w = settings.battery_power_value_w
            dead_zone = settings.battery_power_dead_zone_w
            offset = settings.battery_power_offset_w
            upper_threshold = offset + (dead_zone / 2)
            lower_threshold = offset - (dead_zone / 2)
            self._current_output = self._process_battery_power_ramp(
                battery_value_w=battery_w,
                upper_threshold=upper_threshold,
                lower_threshold=lower_threshold,
                current_output=self._current_output,
                ramp_up_step=settings.battery_power_ramp_up_power_step,
                ramp_up_cycle=settings.battery_power_ramp_up_power_cycle,
                ramp_down_step=settings.battery_power_ramp_down_power_step,
                ramp_down_cycle=settings.battery_power_ramp_down_power_cycle,
            )
            LOGGER.debug(
                "PowerAutomation battery: battery_w=%.1f, zone=[%.0f..%.0f], output=%.1f%%",
                battery_w, lower_threshold, upper_threshold, self._current_output,
            )
            # Obrátená logika: nabíjanie → ramp down, vybíjanie → ramp up
            if battery_w > upper_threshold and settings.battery_power_ramp_down_power_step > 0 and self._current_output > 0:
                self._set_ramp_delay(settings.battery_power_ramp_down_power_cycle)
            elif battery_w < lower_threshold and settings.battery_power_ramp_up_power_step > 0 and self._current_output < 100:
                self._set_ramp_delay(settings.battery_power_ramp_up_power_cycle)

            result = max(0, min(100, int(round(self._current_output))))
            return result

        # ---------------------------------------------------------------
        # Neznáma stratégia → žiadne obmedzenie
        # ---------------------------------------------------------------
        LOGGER.warning("PowerAutomation: unknown strategy '%s', returning 100%%", strategy)
        return 100

    def _set_ramp_delay(self, cycle_seconds: float) -> None:
        """Nastaví ramp_active a aktualizuje next_ramp_delay (minimálny zo všetkých zdrojov)."""
        if cycle_seconds <= 0:
            cycle_seconds = 1
        self._ramp_active = True
        if self._next_ramp_delay <= 0:
            self._next_ramp_delay = cycle_seconds
        else:
            self._next_ramp_delay = min(self._next_ramp_delay, cycle_seconds)

    # ===================================================================
    # Privátne metódy – rampa pre solárny senzor
    # ===================================================================

    def _process_solar_ramp(
        self,
        target: float,
        current_output: float,
        ramp_up_step: int,
        ramp_up_cycle: int,
        ramp_down_step: int,
        ramp_down_cycle: int,
    ) -> float:
        """Spracovanie rampovania výkonu podľa solárneho senzora.

        Ak je target > current → rampa hore (ramp up).
        Ak je target < current → rampa dole (ramp down).
        Ak je step = 0, príslušný smer je vypnutý.

        Aplikuje maximálne jeden krok na volanie. Ďalší krok sa vykoná
        pri ďalšom zavolaní controllera (naplánovanom cez self-scheduling).

        Args:
            target: cieľová hodnota výkonu (solar_radiation_value_percent)
            current_output: aktuálna hodnota výstupu automatizácie
            ramp_up_step: veľkosť kroku pri zvyšovaní [%]
            ramp_up_cycle: čas medzi krokmi pri zvyšovaní [s]
            ramp_down_step: veľkosť kroku pri znižovaní [%]
            ramp_down_cycle: čas medzi krokmi pri znižovaní [s]

        Returns:
            float: nová hodnota výstupu po aplikácii rampy
        """
        now = time.monotonic()

        if target > current_output:
            # Zvyšovanie výkonu
            if ramp_up_step == 0:
                LOGGER.debug("PowerAutomation solar ramp_up disabled (step=0)")
                return current_output

            if ramp_up_cycle <= 0:
                ramp_up_cycle = 1

            elapsed = now - self._solar_last_ramp_time
            if elapsed >= ramp_up_cycle:
                new_output = min(target, current_output + ramp_up_step)
                self._solar_last_ramp_time = now
                LOGGER.debug(
                    "PowerAutomation solar ramp UP: %.1f → %.1f (step=%d, elapsed=%.1fs)",
                    current_output, new_output, ramp_up_step, elapsed,
                )
                return new_output

        elif target < current_output:
            # Znižovanie výkonu
            if ramp_down_step == 0:
                LOGGER.debug("PowerAutomation solar ramp_down disabled (step=0)")
                return current_output

            if ramp_down_cycle <= 0:
                ramp_down_cycle = 1

            elapsed = now - self._solar_last_ramp_time
            if elapsed >= ramp_down_cycle:
                new_output = max(target, current_output - ramp_down_step)
                self._solar_last_ramp_time = now
                LOGGER.debug(
                    "PowerAutomation solar ramp DOWN: %.1f → %.1f (step=%d, elapsed=%.1fs)",
                    current_output, new_output, ramp_down_step, elapsed,
                )
                return new_output

        # Target == current alebo ešte neuplynul čas cyklu
        return current_output

    # ===================================================================
    # Privátne metódy – rampa pre PV výkon
    # ===================================================================

    def _process_pv_power_ramp(
        self,
        target: float,
        current_output: float,
        ramp_up_step: int,
        ramp_up_cycle: int,
        ramp_down_step: int,
        ramp_down_cycle: int,
    ) -> float:
        """Spracovanie rampovania výkonu podľa PV výkonu.

        Analogické k _process_solar_ramp, ale používa vlastný časovač.

        Args:
            target: cieľová hodnota výkonu (z pv_power_max_power_percent * pv_power_ratio)
            current_output: aktuálna hodnota výstupu automatizácie
            ramp_up_step: veľkosť kroku pri zvyšovaní [%]
            ramp_up_cycle: čas medzi krokmi pri zvyšovaní [s]
            ramp_down_step: veľkosť kroku pri znižovaní [%]
            ramp_down_cycle: čas medzi krokmi pri znižovaní [s]

        Returns:
            float: nová hodnota výstupu po aplikácii rampy
        """
        now = time.monotonic()

        if target > current_output:
            if ramp_up_step == 0:
                LOGGER.debug("PowerAutomation pv ramp_up disabled (step=0)")
                return current_output

            if ramp_up_cycle <= 0:
                ramp_up_cycle = 1

            elapsed = now - self._pv_last_ramp_time
            if elapsed >= ramp_up_cycle:
                new_output = min(target, current_output + ramp_up_step)
                self._pv_last_ramp_time = now
                LOGGER.debug(
                    "PowerAutomation pv ramp UP: %.1f → %.1f (step=%d, elapsed=%.1fs)",
                    current_output, new_output, ramp_up_step, elapsed,
                )
                return new_output

        elif target < current_output:
            if ramp_down_step == 0:
                LOGGER.debug("PowerAutomation pv ramp_down disabled (step=0)")
                return current_output

            if ramp_down_cycle <= 0:
                ramp_down_cycle = 1

            elapsed = now - self._pv_last_ramp_time
            if elapsed >= ramp_down_cycle:
                new_output = max(target, current_output - ramp_down_step)
                self._pv_last_ramp_time = now
                LOGGER.debug(
                    "PowerAutomation pv ramp DOWN: %.1f → %.1f (step=%d, elapsed=%.1fs)",
                    current_output, new_output, ramp_down_step, elapsed,
                )
                return new_output

        # Target == current alebo ešte neuplynul čas cyklu
        return current_output

    # ===================================================================
    # Privátne metódy – rampa pre riadenie podľa elektromera
    # ===================================================================

    def _process_power_grid_ramp(
        self,
        grid_value_w: float,
        upper_threshold: float,
        lower_threshold: float,
        current_output: float,
        ramp_up_step: int,
        ramp_up_cycle: int,
        ramp_down_step: int,
        ramp_down_cycle: int,
    ) -> float:
        """Spracovanie rampovania výkonu podľa prietoku na elektromeri.

        Cieľom je vybalancovať prietok energie cez elektromer.
        Ak grid_value_w > upper_threshold → zvýšiť výkon špirály (prebytok).
        Ak grid_value_w < lower_threshold → znížiť výkon špirály (odber).
        Medzi lower_threshold a upper_threshold → výkon sa nemení (mŕtva zóna).

        Prahy sú vypočítané z dead_zone a offset:
            upper_threshold = offset + dead_zone
            lower_threshold = offset - dead_zone

        Args:
            grid_value_w: aktuálna hodnota z elektromera [W]
            upper_threshold: horný prah mŕtvej zóny [W]
            lower_threshold: dolný prah mŕtvej zóny [W]
            current_output: aktuálna hodnota výstupu automatizácie [%]
            ramp_up_step: veľkosť kroku pri zvyšovaní [%]
            ramp_up_cycle: čas medzi krokmi pri zvyšovaní [s]
            ramp_down_step: veľkosť kroku pri znižovaní [%]
            ramp_down_cycle: čas medzi krokmi pri znižovaní [s]

        Returns:
            float: nová hodnota výstupu po aplikácii rampy
        """
        now = time.monotonic()

        if grid_value_w > upper_threshold:
            # Prebytok – zvyšovať výkon špirály
            if ramp_up_step == 0:
                LOGGER.debug("PowerAutomation grid ramp_up disabled (step=0)")
                return current_output

            if ramp_up_cycle <= 0:
                ramp_up_cycle = 1

            elapsed = now - self._power_grid_last_ramp_time
            if elapsed >= ramp_up_cycle:
                new_output = min(100.0, current_output + ramp_up_step)
                self._power_grid_last_ramp_time = now
                LOGGER.debug(
                    "PowerAutomation grid ramp UP: %.1f → %.1f (step=%d, grid=%.0fW, threshold=%.0f, elapsed=%.1fs)",
                    current_output, new_output, ramp_up_step, grid_value_w, upper_threshold, elapsed,
                )
                return new_output

        elif grid_value_w < lower_threshold:
            # Odber – znižovať výkon špirály
            if ramp_down_step == 0:
                LOGGER.debug("PowerAutomation grid ramp_down disabled (step=0)")
                return current_output

            if ramp_down_cycle <= 0:
                ramp_down_cycle = 1

            elapsed = now - self._power_grid_last_ramp_time
            if elapsed >= ramp_down_cycle:
                new_output = max(0.0, current_output - ramp_down_step)
                self._power_grid_last_ramp_time = now
                LOGGER.debug(
                    "PowerAutomation grid ramp DOWN: %.1f → %.1f (step=%d, grid=%.0fW, threshold=%.0f, elapsed=%.1fs)",
                    current_output, new_output, ramp_down_step, grid_value_w, lower_threshold, elapsed,
                )
                return new_output

        # V mŕtvej zóne alebo ešte neuplynul čas cyklu
        return current_output

    # ===================================================================
    # Privátne metódy – rampa pre riadenie podľa batérie
    # ===================================================================

    def _process_battery_power_ramp(
        self,
        battery_value_w: float,
        upper_threshold: float,
        lower_threshold: float,
        current_output: float,
        ramp_up_step: int,
        ramp_up_cycle: int,
        ramp_down_step: int,
        ramp_down_cycle: int,
    ) -> float:
        """Spracovanie rampovania výkonu podľa výkonu batérie.

        Obrátená logika oproti power_grid:
        Ak battery_value_w > upper_threshold (nabíjanie) → znížiť výkon špirály.
        Ak battery_value_w < lower_threshold (vybíjanie) → zvýšiť výkon špirály.
        Medzi lower_threshold a upper_threshold → výkon sa nemení (mŕtva zóna).

        Args:
            battery_value_w: aktuálna hodnota z batérie [W]
            upper_threshold: horný prah mŕtvej zóny [W]
            lower_threshold: dolný prah mŕtvej zóny [W]
            current_output: aktuálna hodnota výstupu automatizácie [%]
            ramp_up_step: veľkosť kroku pri zvyšovaní výkonu špirály [%]
            ramp_up_cycle: čas medzi krokmi pri zvyšovaní [s]
            ramp_down_step: veľkosť kroku pri znižovaní výkonu špirály [%]
            ramp_down_cycle: čas medzi krokmi pri znižovaní [s]

        Returns:
            float: nová hodnota výstupu po aplikácii rampy
        """
        now = time.monotonic()

        if battery_value_w > upper_threshold:
            # Nabíjanie – znižovať výkon špirály (batéria potrebuje energiu)
            if ramp_down_step == 0:
                LOGGER.debug("PowerAutomation battery ramp_down disabled (step=0)")
                return current_output

            if ramp_down_cycle <= 0:
                ramp_down_cycle = 1

            elapsed = now - self._battery_last_ramp_time
            if elapsed >= ramp_down_cycle:
                new_output = max(0.0, current_output - ramp_down_step)
                self._battery_last_ramp_time = now
                LOGGER.debug(
                    "PowerAutomation battery ramp DOWN: %.1f → %.1f (step=%d, battery=%.0fW, threshold=%.0f, elapsed=%.1fs)",
                    current_output, new_output, ramp_down_step, battery_value_w, upper_threshold, elapsed,
                )
                return new_output

        elif battery_value_w < lower_threshold:
            # Vybíjanie – zvyšovať výkon špirály (batéria dodáva energiu)
            if ramp_up_step == 0:
                LOGGER.debug("PowerAutomation battery ramp_up disabled (step=0)")
                return current_output

            if ramp_up_cycle <= 0:
                ramp_up_cycle = 1

            elapsed = now - self._battery_last_ramp_time
            if elapsed >= ramp_up_cycle:
                new_output = min(100.0, current_output + ramp_up_step)
                self._battery_last_ramp_time = now
                LOGGER.debug(
                    "PowerAutomation battery ramp UP: %.1f → %.1f (step=%d, battery=%.0fW, threshold=%.0f, elapsed=%.1fs)",
                    current_output, new_output, ramp_up_step, battery_value_w, lower_threshold, elapsed,
                )
                return new_output

        # V mŕtvej zóne alebo ešte neuplynul čas cyklu
        return current_output

    def _strategy_1_battery_delta(
        self,
        battery_power: float,
        upper: float,
        lower: float,
        ramp_up_allowed: bool,
        ramp_down_allowed: bool,
        coil_power_w: float,
        settings,
        ramp_up_fast_threshold_override: float | None = None,
        suppress_slow_down: bool = False,
    ) -> float | None:
        """Vypočíta príspevok batérie pre Strategy 1.

        battery_power > 0: vybíjanie (odber z batérie) → ramp DOWN
        battery_power < 0: dobíjanie (energia ide do batérie) → ramp UP
        upper/lower: okraje mŕtvej zóny (offset ± dead_zone/2)

        Cap algoritmus pri ramp UP: rýchly krok nesmie presiahnuť
        dostupný výkon (vzdialenosť od okraja mŕtvej zóny vo wattoch).
        Ak by presiahol, použije sa pomalý krok.

        ramp_up_fast_threshold_override: ak je nastavené (napr. tesne pred
        úplným nabitím batérie), použije sa namiesto
        settings.strategy_1_battery_ramp_up_fast_threshold - pozri OPRAVU
        (30.9.) v mieste volania tejto funkcie.

        suppress_slow_down: ak True (počas "grace" periódy po probing kroku -
        pozri OPRAVU 30.9. v mieste volania), POMALÁ DOWN korekcia sa
        nevykoná (vráti sa None, akoby bola v mŕtvej zóne) - dáva meniču čas
        zareagovať na novú záťaž skôr, než jeho oneskorenú reakciu vyhodnotíme
        ako "batéria nabíja menej". RÝCHLA/núdzová DOWN korekcia (veľký
        deficit) touto poistkou ovplyvnená NIE JE a zareaguje vždy okamžite.
        """
        # Vybíjanie batérie (battery_power > upper) → ramp DOWN
        if ramp_down_allowed and battery_power > upper:
            # OPRAVA (1.10.) - rozhoduje skutočné prekročenie nad hranicou
            # mŕtvej zóny (overshoot_w), nie surová hodnota battery_power.
            # Pri veľkom offsete (napr. 10000 W) je battery_power vždy veľké
            # číslo aj pri malom reálnom prekročení - porovnanie surovej
            # hodnoty s fast_threshold tak falošne spúšťalo FAST DOWN aj pri
            # zanedbateľnom vybíjaní tesne nad hranicou.
            overshoot_w = battery_power - upper
            if overshoot_w >= settings.strategy_1_battery_ramp_down_fast_threshold:
                step = settings.strategy_1_ramp_down_fast_power_step
                LOGGER.debug(
                    "STRATEGY 1 battery FAST DOWN: step=%d, battery=%.0fW, overshoot=%.0fW, threshold=%.0f",
                    step, battery_power, overshoot_w, settings.strategy_1_battery_ramp_down_fast_threshold,
                )
            else:
                if suppress_slow_down:
                    LOGGER.debug(
                        "STRATEGY 1 battery slow DOWN potlačený (probe grace): battery=%.0fW",
                        battery_power,
                    )
                    return None
                step = settings.strategy_1_ramp_down_slow_power_step
                LOGGER.debug(
                    "STRATEGY 1 battery slow DOWN: step=%d, battery=%.0fW",
                    step, battery_power,
                )
            return -float(step) if step > 0 else None

        # Dobíjanie batérie (battery_power < lower) → ramp UP (s cap algoritmom)
        if ramp_up_allowed and battery_power < lower:
            available_w = abs(battery_power - lower)
            charging_power = abs(battery_power)

            effective_ramp_up_fast_threshold = (
                ramp_up_fast_threshold_override
                if ramp_up_fast_threshold_override is not None
                else settings.strategy_1_battery_ramp_up_fast_threshold
            )
            if charging_power >= effective_ramp_up_fast_threshold:
                # Chceme rýchly krok – skontrolujeme cap
                fast_step_w = (settings.strategy_1_ramp_up_fast_power_step / 100.0) * coil_power_w
                if fast_step_w <= available_w:
                    step = settings.strategy_1_ramp_up_fast_power_step
                    LOGGER.debug(
                        "STRATEGY 1 battery FAST UP: step=%d, battery=%.0fW, available=%.0fW",
                        step, battery_power, available_w,
                    )
                else:
                    step = settings.strategy_1_ramp_up_slow_power_step
                    LOGGER.debug(
                        "STRATEGY 1 battery FAST→SLOW UP (capped): step=%d, battery=%.0fW, "
                        "available=%.0fW, fast_would_be=%.0fW",
                        step, battery_power, available_w, fast_step_w,
                    )
            else:
                step = settings.strategy_1_ramp_up_slow_power_step
                LOGGER.debug(
                    "STRATEGY 1 battery slow UP: step=%d, battery=%.0fW",
                    step, battery_power,
                )
            return float(step) if step > 0 else None

        # V mŕtvej zóne
        return None

    def _strategy_1_grid_delta(
        self,
        power_grid_value: float,
        upper: float,
        lower: float,
        ramp_up_allowed: bool,
        ramp_down_allowed: bool,
        coil_power_w: float,
        settings,
        suppress_slow_down: bool = False,
    ) -> float | None:
        """Vypočíta príspevok gridu pre Strategy 1.

        power_grid_value > 0: export do siete → ramp UP
        power_grid_value < 0: import zo siete → ramp DOWN
        upper/lower: okraje mŕtvej zóny (offset ± dead_zone/2)

        Cap algoritmus pri ramp UP: rýchly krok nesmie presiahnuť
        dostupný výkon exportu (vzdialenosť od okraja mŕtvej zóny).
        Ak by presiahol, použije sa pomalý krok.

        suppress_slow_down: ak True (počas "grace" periódy po probing kroku -
        pozri OPRAVU 30.9. v mieste volania), POMALÁ DOWN korekcia sa
        nevykoná (vráti sa None, akoby bola v mŕtvej zóne). RÝCHLA/núdzová
        DOWN korekcia (veľký import) touto poistkou ovplyvnená NIE JE.
        """
        # Import zo siete (power_grid_value < lower) → ramp DOWN
        if ramp_down_allowed and power_grid_value < lower:
            # OPRAVA (1.10.) - rozhoduje skutočný deficit pod hranicou mŕtvej
            # zóny (deficit_w = lower - power_grid_value), nie surová hodnota
            # abs(power_grid_value). V režime "only_use_power_above_export_limit"
            # je offset veľký (napr. 9700 W), takže power_grid_value je vždy
            # veľké číslo aj pri malom reálnom nedostatku - porovnanie surovej
            # hodnoty s fast_threshold tak falošne spúšťalo FAST DOWN (-10 %)
            # pri bežnej oscilácii exportu tesne pod hranicou, namiesto
            # správnej SLOW DOWN (-1 %) korekcie.
            deficit_w = lower - power_grid_value
            if deficit_w >= settings.strategy_1_power_grid_ramp_down_fast_threshold:
                step = settings.strategy_1_ramp_down_fast_power_step
                LOGGER.debug(
                    "STRATEGY 1 grid FAST DOWN: step=%d, grid=%.0fW, deficit=%.0fW, threshold=%.0f",
                    step, power_grid_value, deficit_w, settings.strategy_1_power_grid_ramp_down_fast_threshold,
                )
            else:
                if suppress_slow_down:
                    LOGGER.debug(
                        "STRATEGY 1 grid slow DOWN potlačený (probe grace): grid=%.0fW",
                        power_grid_value,
                    )
                    return None
                step = settings.strategy_1_ramp_down_slow_power_step
                LOGGER.debug(
                    "STRATEGY 1 grid slow DOWN: step=%d, grid=%.0fW",
                    step, power_grid_value,
                )
            return -float(step) if step > 0 else None

        # Export do siete (power_grid_value > upper) → ramp UP (s cap algoritmom)
        if ramp_up_allowed and power_grid_value > upper:
            available_w = power_grid_value - upper

            if power_grid_value >= settings.strategy_1_power_grid_ramp_up_fast_threshold:
                # Chceme rýchly krok – skontrolujeme cap
                fast_step_w = (settings.strategy_1_ramp_up_fast_power_step / 100.0) * coil_power_w
                if fast_step_w <= available_w:
                    step = settings.strategy_1_ramp_up_fast_power_step
                    LOGGER.debug(
                        "STRATEGY 1 grid FAST UP: step=%d, grid=%.0fW, available=%.0fW",
                        step, power_grid_value, available_w,
                    )
                else:
                    step = settings.strategy_1_ramp_up_slow_power_step
                    LOGGER.debug(
                        "STRATEGY 1 grid FAST→SLOW UP (capped): step=%d, grid=%.0fW, "
                        "available=%.0fW, fast_would_be=%.0fW",
                        step, power_grid_value, available_w, fast_step_w,
                    )
            else:
                step = settings.strategy_1_ramp_up_slow_power_step
                LOGGER.debug(
                    "STRATEGY 1 grid slow UP: step=%d, grid=%.0fW",
                    step, power_grid_value,
                )
            return float(step) if step > 0 else None

        # V mŕtvej zóne
        return None

    def _strategy_2_grid_delta(
        self,
        power_grid_value: float,
        upper: float,
        lower: float,
        ramp_up_allowed: bool,
        ramp_down_allowed: bool,
        coil_power_w: float,
        settings,
    ) -> float | None:
        """Vypočíta príspevok gridu pre Strategy 2 (Grid + Solar, bez batérie).

        Identická logika ako _strategy_1_grid_delta, číta však strategy_2_* settings.
        """
        # Import zo siete (power_grid_value < lower) → ramp DOWN
        if ramp_down_allowed and power_grid_value < lower:
            import_power = abs(power_grid_value)
            if import_power >= settings.strategy_2_power_grid_ramp_down_fast_threshold:
                step = settings.strategy_2_ramp_down_fast_power_step
                LOGGER.debug(
                    "STRATEGY 2 grid FAST DOWN: step=%d, grid=%.0fW, threshold=%.0f",
                    step, power_grid_value, settings.strategy_2_power_grid_ramp_down_fast_threshold,
                )
            else:
                step = settings.strategy_2_ramp_down_slow_power_step
                LOGGER.debug(
                    "STRATEGY 2 grid slow DOWN: step=%d, grid=%.0fW",
                    step, power_grid_value,
                )
            return -float(step) if step > 0 else None

        # Export do siete (power_grid_value > upper) → ramp UP (s cap algoritmom)
        if ramp_up_allowed and power_grid_value > upper:
            available_w = power_grid_value - upper

            if power_grid_value >= settings.strategy_2_power_grid_ramp_up_fast_threshold:
                fast_step_w = (settings.strategy_2_ramp_up_fast_power_step / 100.0) * coil_power_w
                if fast_step_w <= available_w:
                    step = settings.strategy_2_ramp_up_fast_power_step
                    LOGGER.debug(
                        "STRATEGY 2 grid FAST UP: step=%d, grid=%.0fW, available=%.0fW",
                        step, power_grid_value, available_w,
                    )
                else:
                    step = settings.strategy_2_ramp_up_slow_power_step
                    LOGGER.debug(
                        "STRATEGY 2 grid FAST→SLOW UP (capped): step=%d, grid=%.0fW, "
                        "available=%.0fW, fast_would_be=%.0fW",
                        step, power_grid_value, available_w, fast_step_w,
                    )
            else:
                step = settings.strategy_2_ramp_up_slow_power_step
                LOGGER.debug(
                    "STRATEGY 2 grid slow UP: step=%d, grid=%.0fW",
                    step, power_grid_value,
                )
            return float(step) if step > 0 else None

        # V mŕtvej zóne
        return None
