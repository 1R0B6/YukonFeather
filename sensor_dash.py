#!/usr/bin/env python3
"""
Robust curses dashboard for:
- Adafruit SCD-30
- Adafruit INA228
- Adafruit LSM6DSOX + LIS3MDL

Features:
- Keeps running if any sensor is missing
- Auto-detects supported I2C addresses
- Handles disconnect/read failures gracefully
- Human-readable live terminal display
- Logs CSV to a unique file per session
- Prevents curses crash if terminal is too small

Run:
    python3 sensor_dash.py
or:
    ./sensor_dash.py

Exit:
    Press q
    Press r to force a rescan
"""

import csv
import curses
import math
import time
import traceback
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Tuple

import board
import busio

import adafruit_scd30
import adafruit_ina228
from adafruit_lsm6ds.lsm6dsox import LSM6DSOX
from adafruit_lis3mdl import LIS3MDL


# Known address candidates
SCD30_ADDRESSES = [0x61]
INA228_ADDRESSES = [0x40, 0x41, 0x44, 0x45]
LSM6DSOX_ADDRESSES = [0x6A, 0x6B]
LIS3MDL_ADDRESSES = [0x1C, 0x1E]


def fmt(value: Optional[float], pattern: str = ".2f", suffix: str = "") -> str:
    if value is None:
        return "--"
    try:
        return f"{format(value, pattern)}{suffix}"
    except Exception:
        return f"{value}{suffix}"


def mag3(v: Optional[Tuple[float, float, float]]) -> Optional[float]:
    if v is None:
        return None
    x, y, z = v
    return math.sqrt(x * x + y * y + z * z)


def age_text(last_ok: Optional[float]) -> str:
    if last_ok is None:
        return "never"
    age = time.time() - last_ok
    if age < 1:
        return "just now"
    if age < 60:
        return f"{age:.1f}s ago"
    return f"{age / 60:.1f}m ago"


def safe_tuple3(value) -> Optional[Tuple[float, float, float]]:
    try:
        return (float(value[0]), float(value[1]), float(value[2]))
    except Exception:
        return None


@dataclass
class SensorState:
    name: str
    present: bool = False
    enabled: bool = False
    address: Optional[int] = None
    status: str = "Not initialized"
    last_ok: Optional[float] = None
    error_count: int = 0

    def mark_ok(self, status: str = "OK") -> None:
        self.present = True
        self.enabled = True
        self.status = status
        self.last_ok = time.time()

    def mark_error(self, msg: str) -> None:
        self.error_count += 1
        self.status = msg

    def mark_missing(self, msg: str = "Not detected") -> None:
        self.present = False
        self.enabled = False
        self.status = msg


@dataclass
class SCD30State(SensorState):
    co2_ppm: Optional[float] = None
    temp_c: Optional[float] = None
    rh_percent: Optional[float] = None


@dataclass
class INA228State(SensorState):
    bus_v: Optional[float] = None
    current_a: Optional[float] = None
    power_w: Optional[float] = None
    shunt_v: Optional[float] = None
    energy_j: Optional[float] = None
    die_temp_c: Optional[float] = None


@dataclass
class IMUState(SensorState):
    mag_address: Optional[int] = None
    accel: Optional[Tuple[float, float, float]] = None
    gyro: Optional[Tuple[float, float, float]] = None
    mag: Optional[Tuple[float, float, float]] = None


class DashboardApp:
    def __init__(self) -> None:
        # Blinka on Raspberry Pi often ignores requested I2C frequency.
        # That warning is expected and not fatal.
        self.i2c = busio.I2C(board.SCL, board.SDA, frequency=50000)

        self.scd30 = None
        self.ina228 = None
        self.lsm6dsox = None
        self.lis3mdl = None

        self.scd30_state = SCD30State(name="SCD-30")
        self.ina228_state = INA228State(name="INA228")
        self.imu_state = IMUState(name="LSM6DSOX + LIS3MDL")

        self.start_time = time.time()
        self.session_timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.log_filename = f"sensor_log_{self.session_timestamp}.csv"

        self.last_scan_addresses: List[int] = []
        self.last_scan_time: Optional[float] = None
        self.global_status = "Starting"

        self.csv_file = open(self.log_filename, "w", newline="", encoding="utf-8")
        self.csv_writer = csv.writer(self.csv_file)
        self.write_csv_header()

    def write_csv_header(self) -> None:
        self.csv_writer.writerow([
            "timestamp",
            "uptime_s",
            "i2c_scan",

            "scd30_present",
            "scd30_enabled",
            "scd30_address",
            "scd30_status",
            "scd30_co2_ppm",
            "scd30_temp_c",
            "scd30_rh_percent",

            "ina228_present",
            "ina228_enabled",
            "ina228_address",
            "ina228_status",
            "ina228_bus_v",
            "ina228_current_a",
            "ina228_power_w",
            "ina228_shunt_v",
            "ina228_energy_j",
            "ina228_die_temp_c",

            "imu_present",
            "imu_enabled",
            "imu_lsm6dsox_address",
            "imu_lis3mdl_address",
            "imu_status",
            "imu_ax",
            "imu_ay",
            "imu_az",
            "imu_gx",
            "imu_gy",
            "imu_gz",
            "imu_mx",
            "imu_my",
            "imu_mz",
            "imu_accel_mag",
            "imu_gyro_mag",
            "imu_mag_mag",
        ])
        self.csv_file.flush()

    def log_csv_row(self) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        uptime = round(time.time() - self.start_time, 3)
        i2c_scan = " ".join(f"0x{a:02X}" for a in self.last_scan_addresses)

        ax, ay, az = self.imu_state.accel or (None, None, None)
        gx, gy, gz = self.imu_state.gyro or (None, None, None)
        mx, my, mz = self.imu_state.mag or (None, None, None)

        self.csv_writer.writerow([
            now,
            uptime,
            i2c_scan,

            self.scd30_state.present,
            self.scd30_state.enabled,
            f"0x{self.scd30_state.address:02X}" if self.scd30_state.address is not None else "",
            self.scd30_state.status,
            self.scd30_state.co2_ppm,
            self.scd30_state.temp_c,
            self.scd30_state.rh_percent,

            self.ina228_state.present,
            self.ina228_state.enabled,
            f"0x{self.ina228_state.address:02X}" if self.ina228_state.address is not None else "",
            self.ina228_state.status,
            self.ina228_state.bus_v,
            self.ina228_state.current_a,
            self.ina228_state.power_w,
            self.ina228_state.shunt_v,
            self.ina228_state.energy_j,
            self.ina228_state.die_temp_c,

            self.imu_state.present,
            self.imu_state.enabled,
            f"0x{self.imu_state.address:02X}" if self.imu_state.address is not None else "",
            f"0x{self.imu_state.mag_address:02X}" if self.imu_state.mag_address is not None else "",
            self.imu_state.status,
            ax, ay, az,
            gx, gy, gz,
            mx, my, mz,
            mag3(self.imu_state.accel),
            mag3(self.imu_state.gyro),
            mag3(self.imu_state.mag),
        ])
        self.csv_file.flush()

    def close_log(self) -> None:
        try:
            self.csv_file.flush()
            self.csv_file.close()
        except Exception:
            pass

    def scan_bus(self) -> List[int]:
        try:
            while not self.i2c.try_lock():
                time.sleep(0.01)
            addresses = list(self.i2c.scan())
            addresses.sort()
            self.last_scan_addresses = addresses
            self.last_scan_time = time.time()
            return addresses
        finally:
            try:
                self.i2c.unlock()
            except Exception:
                pass

    def detect_scd30(self, bus_scan: List[int]) -> None:
        self.scd30 = None
        self.scd30_state.mark_missing("Not detected on bus")
        self.scd30_state.address = None

        for addr in SCD30_ADDRESSES:
            if addr not in bus_scan:
                continue
            try:
                self.scd30 = adafruit_scd30.SCD30(self.i2c, address=addr)
                self.scd30_state.address = addr
                self.scd30_state.mark_ok("Initialized")
                return
            except TypeError:
                try:
                    self.scd30 = adafruit_scd30.SCD30(self.i2c)
                    self.scd30_state.address = addr
                    self.scd30_state.mark_ok("Initialized")
                    return
                except Exception as exc:
                    self.scd30_state.mark_error(f"Init failed at 0x{addr:02X}: {exc}")
            except Exception as exc:
                self.scd30_state.mark_error(f"Init failed at 0x{addr:02X}: {exc}")

    def detect_ina228(self, bus_scan: List[int]) -> None:
        self.ina228 = None
        self.ina228_state.mark_missing("Not detected on bus")
        self.ina228_state.address = None

        for addr in INA228_ADDRESSES:
            if addr not in bus_scan:
                continue
            try:
                self.ina228 = adafruit_ina228.INA228(self.i2c, addr=addr)
                self.ina228_state.address = addr
                self.ina228_state.mark_ok("Initialized")
                return
            except TypeError:
                try:
                    self.ina228 = adafruit_ina228.INA228(self.i2c, address=addr)
                    self.ina228_state.address = addr
                    self.ina228_state.mark_ok("Initialized")
                    return
                except Exception as exc:
                    self.ina228_state.mark_error(f"Init failed at 0x{addr:02X}: {exc}")
            except Exception as exc:
                self.ina228_state.mark_error(f"Init failed at 0x{addr:02X}: {exc}")

    def detect_imu(self, bus_scan: List[int]) -> None:
        self.lsm6dsox = None
        self.lis3mdl = None
        self.imu_state.mark_missing("Accel/gyro and magnetometer not detected")
        self.imu_state.address = None
        self.imu_state.mag_address = None

        lsm_addr = next((a for a in LSM6DSOX_ADDRESSES if a in bus_scan), None)
        mag_addr = next((a for a in LIS3MDL_ADDRESSES if a in bus_scan), None)

        if lsm_addr is None and mag_addr is None:
            return

        status_parts = []

        if lsm_addr is not None:
            try:
                self.lsm6dsox = LSM6DSOX(self.i2c, address=lsm_addr)
                self.imu_state.address = lsm_addr
                status_parts.append(f"LSM6DSOX @ 0x{lsm_addr:02X}")
            except Exception as exc:
                status_parts.append(f"LSM6DSOX init failed @ 0x{lsm_addr:02X}: {exc}")

        if mag_addr is not None:
            try:
                self.lis3mdl = LIS3MDL(self.i2c, address=mag_addr)
                self.imu_state.mag_address = mag_addr
                status_parts.append(f"LIS3MDL @ 0x{mag_addr:02X}")
            except Exception as exc:
                status_parts.append(f"LIS3MDL init failed @ 0x{mag_addr:02X}: {exc}")

        if self.lsm6dsox is not None or self.lis3mdl is not None:
            self.imu_state.present = True
            self.imu_state.enabled = True
            self.imu_state.status = " | ".join(status_parts)
            self.imu_state.last_ok = time.time()
        else:
            self.imu_state.status = " | ".join(status_parts) if status_parts else "Not detected"

    def detect_all(self) -> None:
        bus_scan = self.scan_bus()
        self.detect_scd30(bus_scan)
        self.detect_ina228(bus_scan)
        self.detect_imu(bus_scan)
        self.global_status = "Running"

    def maybe_recover_missing(self) -> None:
        bus_scan = self.scan_bus()

        if self.scd30 is None:
            self.detect_scd30(bus_scan)
        if self.ina228 is None:
            self.detect_ina228(bus_scan)
        if self.lsm6dsox is None or self.lis3mdl is None:
            self.detect_imu(bus_scan)

    def update_scd30(self) -> None:
        if self.scd30 is None:
            self.scd30_state.mark_missing("Disabled / not detected")
            return

        try:
            if self.scd30.data_available:
                self.scd30_state.co2_ppm = float(self.scd30.CO2)
                self.scd30_state.temp_c = float(self.scd30.temperature)
                self.scd30_state.rh_percent = float(self.scd30.relative_humidity)
                self.scd30_state.mark_ok("Fresh sample")
            else:
                self.scd30_state.status = "Waiting for next sample"
        except Exception as exc:
            self.scd30_state.mark_error(f"Read error: {exc}")
            self.scd30 = None
            self.scd30_state.enabled = False

    def update_ina228(self) -> None:
        if self.ina228 is None:
            self.ina228_state.mark_missing("Disabled / not detected")
            return

        try:
            self.ina228_state.bus_v = float(self.ina228.bus_voltage)
            self.ina228_state.current_a = float(self.ina228.current)
            self.ina228_state.power_w = float(self.ina228.power)
            self.ina228_state.shunt_v = float(self.ina228.shunt_voltage)
            try:
                self.ina228_state.energy_j = float(self.ina228.energy)
            except Exception:
                self.ina228_state.energy_j = None
            try:
                self.ina228_state.die_temp_c = float(self.ina228.die_temperature)
            except Exception:
                self.ina228_state.die_temp_c = None
            self.ina228_state.mark_ok("Fresh sample")
        except Exception as exc:
            self.ina228_state.mark_error(f"Read error: {exc}")
            self.ina228 = None
            self.ina228_state.enabled = False

    def update_imu(self) -> None:
        if self.lsm6dsox is None and self.lis3mdl is None:
            self.imu_state.mark_missing("Disabled / not detected")
            return

        got_any = False
        errors = []

        if self.lsm6dsox is not None:
            try:
                self.imu_state.accel = safe_tuple3(self.lsm6dsox.acceleration)
                self.imu_state.gyro = safe_tuple3(self.lsm6dsox.gyro)
                got_any = True
            except Exception as exc:
                errors.append(f"LSM6DSOX read error: {exc}")
                self.lsm6dsox = None

        if self.lis3mdl is not None:
            try:
                self.imu_state.mag = safe_tuple3(self.lis3mdl.magnetic)
                got_any = True
            except Exception as exc:
                errors.append(f"LIS3MDL read error: {exc}")
                self.lis3mdl = None

        if got_any:
            self.imu_state.mark_ok("Fresh sample")
        else:
            self.imu_state.mark_error(" | ".join(errors) if errors else "No IMU data")
            self.imu_state.enabled = False

    def color_for_sensor(self, state: SensorState) -> int:
        if state.enabled and state.last_ok is not None:
            return 2
        if "Waiting" in state.status:
            return 3
        if "Not detected" in state.status or "Disabled" in state.status:
            return 4
        return 1

    def safe_addstr(self, stdscr, row: int, col: int, text: str, width: int, attr: int = 0) -> bool:
        height, _ = stdscr.getmaxyx()
        if row >= height - 1:
            return False
        try:
            stdscr.addstr(row, col, text[:max(1, width - 2)], attr)
            return True
        except curses.error:
            return False

    def draw_header(self, stdscr, y: int, x: int, width: int) -> int:
        uptime = time.time() - self.start_time
        title = "Raspberry Pi Sensor Dashboard"

        if not self.safe_addstr(stdscr, y, x, title, width, curses.A_BOLD):
            return y
        y += 1

        line = f"Uptime: {uptime:.1f}s   Status: {self.global_status}   Press q to quit, r to rescan"
        if not self.safe_addstr(stdscr, y, x, line, width):
            return y
        y += 1

        if not self.safe_addstr(stdscr, y, x, f"CSV Log: {self.log_filename}", width):
            return y
        y += 1

        if self.last_scan_time is not None:
            addrs = " ".join(f"0x{a:02X}" for a in self.last_scan_addresses) or "(none)"
            if not self.safe_addstr(stdscr, y, x, f"I2C scan: {addrs}", width):
                return y
            y += 1

        height, _ = stdscr.getmaxyx()
        if y < height - 1:
            try:
                stdscr.hline(y, x, "-", max(10, width - 2))
            except curses.error:
                pass
            y += 1

        return y

    def draw_sensor_block(self, stdscr, y: int, x: int, width: int, title: str, state: SensorState, lines: List[str]) -> int:
        height, _ = stdscr.getmaxyx()
        color = curses.color_pair(self.color_for_sensor(state))

        addr_parts = []
        if state.address is not None:
            addr_parts.append(f"main=0x{state.address:02X}")
        if isinstance(state, IMUState) and state.mag_address is not None:
            addr_parts.append(f"mag=0x{state.mag_address:02X}")

        addr_text = ", ".join(addr_parts) if addr_parts else "--"

        if not self.safe_addstr(stdscr, y, x, title, width, curses.A_BOLD | color):
            return height - 1
        y += 1

        addr_line = f"Address: {addr_text}   Last good: {age_text(state.last_ok)}   Errors: {state.error_count}"
        if not self.safe_addstr(stdscr, y, x, addr_line, width, color):
            return height - 1
        y += 1

        if not self.safe_addstr(stdscr, y, x, f"Status : {state.status}", width, color):
            return height - 1
        y += 1

        for line in lines:
            if not self.safe_addstr(stdscr, y, x, line, width):
                return height - 1
            y += 1

        if y < height - 1:
            try:
                stdscr.hline(y, x, "-", max(10, width - 2))
            except curses.error:
                pass
            y += 1

        return y

    def render(self, stdscr) -> None:
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        y = 0
        x = 0

        if height < 12 or width < 60:
            self.safe_addstr(stdscr, 0, 0, f"Terminal too small: {width}x{height}. Resize larger.", width)
            stdscr.refresh()
            return

        y = self.draw_header(stdscr, y, x, width)

        scd_lines = [
            f"CO2         : {fmt(self.scd30_state.co2_ppm, '.0f', ' ppm')}",
            f"Temperature : {fmt(self.scd30_state.temp_c, '.2f', ' C')}",
            f"Humidity    : {fmt(self.scd30_state.rh_percent, '.2f', ' %RH')}",
        ]
        if self.scd30_state.co2_ppm is not None:
            if self.scd30_state.co2_ppm < 600:
                note = "fresh / well ventilated"
            elif self.scd30_state.co2_ppm < 1000:
                note = "typical indoor"
            elif self.scd30_state.co2_ppm < 1500:
                note = "elevated"
            else:
                note = "high CO2"
            scd_lines.append(f"Interpret.   : {note}")

        y = self.draw_sensor_block(stdscr, y, x, width, "SCD-30 Environmental", self.scd30_state, scd_lines)
        if y >= height - 2:
            stdscr.refresh()
            return

        ina_lines = [
            f"Bus Voltage  : {fmt(self.ina228_state.bus_v, '.4f', ' V')}",
            f"Current      : {fmt(self.ina228_state.current_a, '.6f', ' A')}   ({fmt(None if self.ina228_state.current_a is None else self.ina228_state.current_a * 1000, '.2f', ' mA')})",
            f"Power        : {fmt(self.ina228_state.power_w, '.6f', ' W')}   ({fmt(None if self.ina228_state.power_w is None else self.ina228_state.power_w * 1000, '.2f', ' mW')})",
            f"Shunt Voltage: {fmt(None if self.ina228_state.shunt_v is None else self.ina228_state.shunt_v * 1000, '.3f', ' mV')}",
            f"Energy       : {fmt(self.ina228_state.energy_j, '.3f', ' J')}",
            f"Die Temp     : {fmt(self.ina228_state.die_temp_c, '.2f', ' C')}",
        ]
        y = self.draw_sensor_block(stdscr, y, x, width, "INA228 Power Monitor", self.ina228_state, ina_lines)
        if y >= height - 2:
            stdscr.refresh()
            return

        accel_mag = mag3(self.imu_state.accel)
        gyro_mag = mag3(self.imu_state.gyro)
        mag_mag = mag3(self.imu_state.mag)

        ax, ay, az = self.imu_state.accel or (None, None, None)
        gx, gy, gz = self.imu_state.gyro or (None, None, None)
        mx, my, mz = self.imu_state.mag or (None, None, None)

        imu_lines = [
            f"Accel        : X={fmt(ax, '.3f')}  Y={fmt(ay, '.3f')}  Z={fmt(az, '.3f')}  m/s^2",
            f"Accel |mag|  : {fmt(accel_mag, '.3f', ' m/s^2')}",
            f"Gyro         : X={fmt(gx, '.3f')}  Y={fmt(gy, '.3f')}  Z={fmt(gz, '.3f')}  rad/s",
            f"Gyro  |mag|  : {fmt(gyro_mag, '.3f', ' rad/s')}",
            f"Mag          : X={fmt(mx, '.3f')}  Y={fmt(my, '.3f')}  Z={fmt(mz, '.3f')}  uT",
            f"Mag   |mag|  : {fmt(mag_mag, '.3f', ' uT')}",
        ]
        if accel_mag is not None:
            if 8.5 <= accel_mag <= 10.8:
                imu_lines.append("Interpret.   : accel magnitude looks normal for a stationary sensor")
            else:
                imu_lines.append("Interpret.   : sensor is moving, tilted, or not at rest")

        self.draw_sensor_block(stdscr, y, x, width, "LSM6DSOX + LIS3MDL Motion", self.imu_state, imu_lines)
        stdscr.refresh()

    def run(self, stdscr) -> None:
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(100)

        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_RED, -1)
            curses.init_pair(2, curses.COLOR_GREEN, -1)
            curses.init_pair(3, curses.COLOR_YELLOW, -1)
            curses.init_pair(4, curses.COLOR_CYAN, -1)

        self.detect_all()

        last_recovery = 0.0
        last_poll = 0.0
        last_log = 0.0

        while True:
            now = time.time()

            ch = stdscr.getch()
            if ch == ord("q"):
                break
            if ch == ord("r"):
                self.detect_all()

            if now - last_poll >= 0.25:
                self.update_scd30()
                self.update_ina228()
                self.update_imu()
                last_poll = now

            if now - last_recovery >= 5.0:
                self.maybe_recover_missing()
                last_recovery = now

            if now - last_log >= 1.0:
                self.log_csv_row()
                last_log = now

            self.render(stdscr)
            time.sleep(0.05)


def main() -> int:
    app = DashboardApp()
    try:
        curses.wrapper(app.run)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        print("Fatal error:")
        print(traceback.format_exc())
        return 1
    finally:
        app.close_log()


if __name__ == "__main__":
    raise SystemExit(main())
